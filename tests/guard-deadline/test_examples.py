"""What an agent sees when a safety check is slow, in each of the five apps, with a check that really sleeps (apps.py). One test for each approved example."""
import json
import shutil
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apps import APPS, FOREVER, HANGS, PAGE, LogPipe, Machine  # noqa: E402

SHELL_CHECKS = {"shell command check": ("bash_rules.py", "refuse_pattern_kill.py"), "browse-only check": ("browse_only.py", "browse_only_hook.py")}  # what sleeps, what holds the limit
MERGE = "ci-main-status --merge-gate o/r && pr-body-check o/r 7 && gh pr merge 7 --match-head-commit %s -R o/r" % ("a" * 40)


@unittest.skipUnless(all(map(shutil.which, ("chezmoi", "jq", "node"))), "chezmoi, jq and node needed")
class SlowChecks(unittest.TestCase):
    def in_every_app(self, prepare, act):
        """{app: (machine, act(machine, app))}, each app on a computer of its own, all at the same time."""
        machines = {app: Machine(self) for app in APPS}
        for machine in machines.values():
            prepare(machine)
        with ThreadPoolExecutor() as pool:
            results = pool.map(lambda app: act(machines[app], app), APPS)
        return {app: (machines[app], result) for app, result in zip(APPS, results)}

    def assert_refused(self, answer, check):
        ran, text = answer
        self.assertFalse(ran)
        self.assertIn("the %s did not finish in 1 seconds" % check, text)
        self.assertIn("did not run", text)
        self.assertIn("stop and tell your lead", text)

    def test_a_shell_command_does_not_run_when_a_check_hangs_and_the_agent_reads_why(self):
        for check, (sleeper, holder) in SHELL_CHECKS.items():
            def prepare(machine):
                machine.slow(sleeper, FOREVER)
                machine.limit(holder, "DEADLINE_S", 1)
            for app, (machine, answer) in self.in_every_app(prepare, lambda m, app: m.attempt(app, "shell", "touch marker")).items():
                with self.subTest(check=check, app=app):
                    self.assert_refused(answer, check)
                    self.assertFalse((machine.home / "marker").exists())

    def test_an_agent_that_changes_an_installed_settings_file_is_not_refused_and_the_other_rules_still_refuse(self):
        def act(machine, app):
            settings = machine.home / ".claude/settings.json"
            settings.parent.mkdir()
            settings.write_text("{}")
            return ([] if app == "codex" else [machine.refused(app, "write", str(settings))], machine.attempt(app, "shell", "echo changed > ~/.claude/settings.json"), settings.read_text(),
                    [machine.refused(app, "shell", command) for command in ("pkill -f server", "chromium https://example.com")])
        for app, (_, (write, shell, text, others)) in self.in_every_app(lambda machine: None, act).items():
            with self.subTest(app=app):
                self.assertEqual((write, shell, text), ([] if app == "codex" else [None], (True, ""), "changed\n"))
                self.assertIn("pkill is refused", others[0] or "")
                self.assertIn("Agents use only Browse", others[1] or "")

    def test_a_page_is_not_published_when_its_check_hangs(self):
        """The control is the same page with a check that answers: it is published."""
        def act(machine, app):
            control = machine.attempt(app, "publish", PAGE)
            published = machine.home / ("published-" + app)
            was_published = published.exists()
            published.unlink(missing_ok=True)
            machine.program("vouch", HANGS)
            answers = []
            for limit, normal in (("LOOKUP_S", 15), ("DEADLINE_S", 35)):  # the limit of its slow lookup runs out, then the check's own
                machine.limit("shartifact_vouch_gate.py", limit, 1)
                answers.append(machine.attempt(app, "publish", PAGE))
                machine.limit("shartifact_vouch_gate.py", limit, normal)
            return control, was_published, answers, published.exists()
        for app, (machine, (control, was_published, answers, published)) in self.in_every_app(lambda machine: None, act).items():
            with self.subTest(app=app):
                self.assertEqual((control, was_published), ((True, ""), True))
                for answer in answers:
                    self.assert_refused(answer, "page check")
                self.assertFalse(published)
                self.assertEqual([(line["check"], line["timed_out_s"]) for line in machine.refusals()], [("page check", 1)] * 2)

    def test_a_raw_merge_is_refused_when_github_is_slow(self):
        """The control is the same command with a GitHub that answers at once that this repository needs no reviewed merge: it runs."""
        def prepare(machine):
            for name in ("ci-main-status", "pr-body-check"):
                machine.program(name, "exit 0")
            machine.program("gh", 'if [ "$1" = api ]; then [ ! -e "$HOME/github-is-slow" ] || %s; echo "{}"; exit 0; fi\ntouch "$HOME/merged"' % HANGS)
            machine.limit("refuse_pattern_kill.py", "LAND_REVIEW_LOOKUP_S", 1)
            (machine.home / "github-is-slow").touch()

        def act(machine, app):
            refused = machine.attempt(app, "shell", MERGE)
            merged = (machine.home / "merged").exists()
            (machine.home / "github-is-slow").unlink()
            return refused, merged, machine.attempt(app, "shell", MERGE), (machine.home / "merged").exists()
        for app, (machine, (refused, merged, control, control_merged)) in self.in_every_app(prepare, act).items():
            with self.subTest(app=app):
                self.assertFalse(refused[0])
                self.assertFalse(merged)
                self.assertIn("the merge check did not finish", refused[1])
                self.assertIn("The merge did not run", refused[1])
                self.assertEqual([line["rule"] for line in machine.refusals()], ["raw_merge"])
                self.assertEqual((control, control_merged), ((True, ""), True))

    def test_a_normal_command_still_runs_when_a_check_takes_five_seconds(self):
        """The limits here are the real ones."""
        def prepare(machine):
            machine.slow("bash_rules.py", 5)
        for app, (machine, answer) in self.in_every_app(prepare, lambda m, app: m.attempt(app, "shell", "touch marker")).items():
            with self.subTest(app=app):
                self.assertEqual(answer, (True, ""))
                self.assertTrue((machine.home / "marker").exists())
                self.assertEqual(machine.refusals(), [])

    def test_a_check_that_takes_long_but_answers_leaves_a_note_and_the_call_goes_through(self):
        """What counts as long is cut from 10 seconds to 0, so every check is slow."""
        def prepare(machine):
            machine.limit("guard_deadline.py", "SLOW_S", 0)
            machine.pipe = LogPipe(machine.log).open()
            self.addCleanup(machine.pipe.close)

        def act(machine, app):
            return machine.attempt(app, "shell", "touch marker"), machine.attempt(app, "publish", PAGE), machine.pipe.notes(3)
        for app, (machine, (shell, page, notes)) in self.in_every_app(prepare, act).items():
            with self.subTest(app=app):
                self.assertEqual((shell, page), ((True, ""), (True, "")))
                self.assertLessEqual({("shell command check", 15), ("browse-only check", 15), ("page check", 35)}, {(note["check"], note["limit_s"]) for note in notes})

    def test_the_guard_log_names_each_check_that_ran_out_of_time_and_when(self):
        machine = Machine(self)
        for sleeper, holder in SHELL_CHECKS.values():
            machine.limit(holder, "DEADLINE_S", 1)
            original = (machine.hooks / sleeper).read_text()
            machine.slow(sleeper, FOREVER)
            machine.attempt("claude", "shell", "true")
            (machine.hooks / sleeper).write_text(original)
        machine.program("vouch", HANGS)
        machine.limit("shartifact_vouch_gate.py", "DEADLINE_S", 1)
        machine.attempt("claude", "publish", PAGE)
        lines = machine.refusals()
        self.assertEqual([line["check"] for line in lines], ["shell command check", "browse-only check", "page check"])
        for line in lines:
            self.assertEqual((line["action"], line["rule"], line["limit"], line["timed_out_s"]), ("refuse", "timed-out", "check", 1))
            self.assertIsNotNone(datetime.fromisoformat(line["ts"]).tzinfo)


if __name__ == "__main__":
    unittest.main()
