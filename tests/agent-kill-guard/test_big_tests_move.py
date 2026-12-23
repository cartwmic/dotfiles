"""A big test run typed on a personal Linux machine is not refused: the hook answers with the same command, `kgate -- ` in front of that run.

Each test runs the real hook script, as the personal profile renders it, with a payload of each program.
    python3 tests/agent-kill-guard/test_big_tests_move.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import hooks_render  # noqa: E402
import inproc  # noqa: E402

MOVED = [  # typed -> what runs
    ("npm test", "kgate -- npm test"),
    ("cd sub && npx vitest run 2>&1 | tail -3", "cd sub && kgate -- npx vitest run 2>&1 | tail -3"),
    ("python3 -m unittest discover -s tests/x > /tmp/out; echo $?", "kgate -- python3 -m unittest discover -s tests/x > /tmp/out; echo $?"),
    ("echo python3; python3 -m unittest\npytest", "echo python3; kgate -- python3 -m unittest\nkgate -- pytest"),
    ("for d in a b; do pytest $d; done", "for d in a b; do kgate -- pytest $d; done"),
    ("X=$(scripts/ci-linux.sh) && echo $X", "X=$(kgate -- scripts/ci-linux.sh) && echo $X"),
    ("bash -c 'cd x && pytest -q'", "bash -c 'cd x && kgate -- pytest -q'"),
    ("timeout 300 python3 -m pytest tests", "kgate -- timeout 300 python3 -m pytest tests"),  # its time limit goes with it
    ("KEY=x npm test; npm test", "KEY=x npm test; kgate -- npm test"),
    # a wrapper that has to stay here stays in front
    ("run-and-wake -- npm test", "run-and-wake -- kgate -- npm test"),
    ("nice -n 19 run-and-wake -- npm test", "nice -n 19 run-and-wake -- kgate -- npm test"),
    ("heavy-gate --wait 60 -- npm test", "heavy-gate --wait 60 -- kgate -- npm test"),
    ("python3 -m unittest discover -s tests/kgate -v", "kgate -- python3 -m unittest discover -s tests/kgate -v"),  # a folder, not the command
]
AS_TYPED = ["git status", "kgate -- npm test", "run-and-wake -- kgate -- npm test", "heavy-gate -- kgate -- npm test", "kgate test tests/x", "npm run typecheck", "pytest a.py::test_b",
            "python3 tests/x/test_y.py", "python3 -m unittest pkg.module.Class.test_name", "git commit -m 'npm test'", "heavy-gate priorities",
            "KEY=x npm test", "cd sub && A=1 B=\"$HOME/x y\" pytest", "env KEY=x npm test", "timeout 9 env KEY=x npm test", "KEY=x timeout 9 npm test",  # the value can be a key
            'npm test -- --token "$API_TOKEN"', "timeout 9 pytest --key ${MY_KEY}", 'pytest tests --password "$(op read op://a/b/c)"',  # kgate keeps the command in its log
            "heavy-gate --wait 60 -- cargo build",  # no test run
            '"pytest" tests']  # a program name in quotes: no place to put it, so it runs here


@unittest.skipUnless(shutil.which("chezmoi") and sys.platform.startswith("linux"), "chezmoi and Linux needed")
class Move(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "repo"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "sub").mkdir()
        (self.repo / "kgate.toml").touch()
        self.log = self.tmp / "guard.jsonl"

    def hook(self, command, profile="personal", tool="Bash", **more):
        """(exit code, the hook's answer or None, stderr)"""
        payload = {"tool_name": tool, "cwd": str(self.repo), "tool_input": {"command": command, **more.pop("args", {})}, **more}
        env = dict(os.environ, HOME=str(self.tmp), AGENT_HARNESS_PROFILE=profile, AGENT_HARNESS_GUARD_LOG=str(self.log))
        done = inproc.run_script(hooks_render.hooks_dir(profile) / "refuse_pattern_kill.py", input=json.dumps(payload), env=env, cwd=str(self.repo), isolated=False)
        return done.returncode, json.loads(done.stdout)["hookSpecificOutput"] if done.stdout else None, done.stderr

    def test_only_the_run_moves_and_the_rest_stays_as_typed(self):
        for typed, runs in MOVED:
            with self.subTest(typed):
                code, answer, stderr = self.hook(typed)
                self.assertEqual((code, answer and answer["updatedInput"]["command"], stderr), (0, runs, ""))
                self.assertEqual(self.hook(runs)[1], None, "the changed command is not changed again")

    def test_everything_else_runs_as_typed(self):
        for typed in AS_TYPED:
            with self.subTest(typed):
                self.assertEqual(self.hook(typed), (0, None, ""))

    def test_the_agent_is_told_and_the_log_holds_no_command_text(self):
        answer = self.hook("npm test -- --hush")[1]
        for said in ("was moved to the cluster", "no exported variable", "the whole output is in the log its last line names"):
            self.assertIn(said, answer["additionalContext"])
        self.assertNotIn("hush", self.log.read_text())
        row = json.loads(self.log.read_text())
        self.assertEqual((row["action"], row["rule"], row["tool"], row["matched"]), ("moved", "heavy", "Bash", "npm test"))

    def test_claude_code_keeps_its_other_inputs_and_its_permission_prompt(self):
        answer = self.hook("npm test", args={"description": "d", "timeout": 5000})[1]
        self.assertEqual(answer["updatedInput"], {"command": "kgate -- npm test", "description": "d", "timeout": 600_000})
        self.assertNotIn("permissionDecision", answer)
        self.assertNotIn("timeout", self.hook("npm test", args={"run_in_background": True})[1]["updatedInput"])

    def test_codex_gets_the_allow_it_needs_and_no_field_it_does_not_know(self):
        answer = self.hook("npm test", turn_id="t")[1]
        self.assertEqual((answer["permissionDecision"], answer["updatedInput"]), ("allow", {"command": "kgate -- npm test"}))

    def test_a_program_whose_guard_passes_no_change_on_is_not_logged_as_moved(self):
        self.assertEqual((self.hook("npm test", tool="Shell"), self.hook("npm test", tool="bash"), self.log.exists()), ((0, None, ""), (0, None, ""), False))

    def test_a_checkout_the_cluster_cannot_take_runs_it_here(self):
        (self.repo / "kgate.toml").unlink()
        for typed in ("npm test", "cd sub && npm test", "cd /nowhere-%d && npm test" % os.getpid()):
            with self.subTest(typed):
                self.assertEqual(self.hook(typed), (0, None, ""))
        self.assertTrue(self.hook('cd "$D" && npm test')[1], "a folder that cannot be told: kgate says what is missing")

    def test_a_refusal_still_wins(self):
        for typed, said in (("npm test; pkill node", "pkill is refused"), ("npm test && git stash", "git stash")):
            with self.subTest(typed):
                code, answer, stderr = self.hook(typed)
                self.assertEqual((code, answer), (2, None))
                self.assertIn(said, stderr)

    def test_the_work_computer_answers_as_before(self):
        self.assertEqual(self.hook("npm test", profile="axon-work-computer"), (0, None, ""))
        self.assertNotIn("on_cluster", hooks_render.render("axon-work-computer") + hooks_render.render("axon-work-computer", hooks_render.CLASSIFIER))

    def test_as_a_real_process(self):
        done = subprocess.run([sys.executable, str(hooks_render.hooks_dir("personal") / "refuse_pattern_kill.py")], capture_output=True, text=True, timeout=30,
                              input=json.dumps({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "npm test"}}),
                              env=dict(os.environ, HOME=str(self.tmp), AGENT_HARNESS_PROFILE="personal", AGENT_HARNESS_GUARD_LOG=str(self.log)))
        self.assertEqual((done.returncode, json.loads(done.stdout)["hookSpecificOutput"]["updatedInput"]["command"]), (0, "kgate -- npm test"))


if __name__ == "__main__":
    unittest.main()
