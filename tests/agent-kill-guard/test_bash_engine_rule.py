"""The bash-engine rule of bash_rules.py: a hand-typed `workflows start|append|event|terminate` (the agent kit's command) on a lead's run (`lead-<slug>-<digits>`) or the coordinator's run
(`coordinator-lead` or `coordinator-lead-<digits>`) is refused and names the command to use; reads, other runs, ids that only look close and the retired `loop-engine` command pass; one command takes the refusal with a logged reason.

Most cases call bash_rules.refusal with a Context (pure). The log lines and exit codes go through the real hook script in a temp copy, with the guard log in a temp file.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_bash_rules as base

bash_rules = base.bash_rules
HOOKS = base.HOOKS

LEAD = "lead-ship-it-3"
LEADS = ["lead-a-1", "lead-ship-it-3", "lead-Foo_bar.baz-12", "lead-a-b-4", "lead-a-1-2"]  # slug made safe as one path component, then the number of the run
COORDINATORS = ["coordinator-lead", "coordinator-lead-2", "coordinator-lead-17"]
WRITES = [  # (verb, the command text for a run id)
    ("start", "workflows start lead '{}' --run-id %s"),
    ("start", "workflows start --run-id %s lead '{}' --label l"),
    ("start", "workflows start lead - --run-id=%s"),
    ("append", "workflows append %s note '{\"a\":1}'"),
    ("event", "workflows event %s approve"),
    ("terminate", "workflows terminate %s"),
    ("terminate", "workflows terminate %s 'stuck for a day'"),
]


def verdict(text, **kw):
    """(rule, message) or None."""
    found = bash_rules.refusal(text, bash_rules.Context(**dict(base.ctx(**kw)._asdict(), platform="linux")))
    return (found[0], str(found[1])) if found else None


def refused(text, **kw):
    found = verdict(text, **kw)
    return found is not None and found[0] == "bash_engine"


class Refused(unittest.TestCase):
    def test_every_write_on_a_lead_run_and_on_the_coordinator_run(self):
        for run in LEADS + COORDINATORS:
            for verb, template in WRITES:
                with self.subTest(run=run, verb=verb, template=template):
                    found = verdict(template % run)
                    self.assertEqual(found[0] if found else None, "bash_engine")
                    self.assertIn("refused in agent sessions", found[1])
                    self.assertIn(run, found[1])

    def test_on_every_profile(self):
        for profile in ("personal", "axon-work-computer", "termux", None):
            with self.subTest(profile=profile):
                self.assertTrue(refused("workflows event lead-a-1 go", profile=profile))

    def test_through_wrappers_shells_and_the_package_manager(self):
        inner = "workflows event %s go" % LEAD
        for text in [
            "env FOO=1 " + inner, "sudo -u agent " + inner, "timeout 30 " + inner, "nohup " + inner + " &", "time " + inner, "run-and-wake -- " + inner,
            "sh -c '%s'" % inner, "bash -lc \"%s\"" % inner, "env -S '%s'" % inner, "sudo sh -c '%s'" % inner,
            "mise exec -- " + inner, "mise x -- " + inner, "mise exec node@24 -- " + inner, "mise x agent-kit@1.0.0 node@24 -- " + inner,
            "mise -C /x exec -- " + inner, "mise exec --yes -j 2 -- " + inner, "mise exec -c '%s'" % inner, "mise x -c \"%s\"" % inner, "mise exec -- sh -c '%s'" % inner,
            "cd /x && " + inner, "true; " + inner, "false || " + inner, "echo go | " + inner, "(" + inner + ")", "x=$(%s)" % inner, "echo `%s`" % inner,
            "/home/agent/.local/share/agent-kit/bin/workflows event %s go" % LEAD, "~/bin/workflows event %s go" % LEAD,
            "sh <<EOF\n%s\nEOF" % inner, "find . -maxdepth 0 -exec %s \\;" % inner, "xargs -n1 " + inner,
            "FOO=1 " + inner,
        ]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_every_flag_spelling_before_and_after_the_verb(self):
        """The flags are the kit's own (`workflows --help`): long only, `--flag value` or `--flag=value`, before or after the verb. The run id is the first word after the verb; `start` names it with `--run-id`."""
        for text in [
            "workflows --json event %s go" % LEAD, "workflows event --json %s go" % LEAD, "workflows event %s go --json" % LEAD,
            "workflows --database /x/y.db event %s go" % LEAD, "workflows --database=/x/y.db event %s go" % LEAD, "workflows event --database /x/y.db %s go" % LEAD,
            "workflows --config c.toml --timeout-ms 5 event %s go" % LEAD, "workflows --timeout-ms=5 --json terminate %s" % LEAD,
            "workflows terminate -- %s" % LEAD, "workflows append --record-id r1 %s note '{}'" % LEAD, "workflows append --record-id=r1 %s note '{}'" % LEAD,
            "workflows start --label l --run-id %s p '{}'" % LEAD, "workflows start p '{}' --run-id=%s --label=l" % LEAD, "workflows start p '{}' --label l --run-id %s" % LEAD,
            "workflows --run-id %s start p '{}'" % LEAD, "workflows -- terminate %s" % LEAD, "workflows --json -- event %s go" % LEAD,
            "workflows --database /x.db --config c.toml terminate %s" % LEAD, "workflows --database=/x.db --config=c.toml terminate %s" % LEAD,
            "workflows terminate %s 'a reason with several words'" % LEAD, "workflows append %s note - --record-id r < note.json" % LEAD,
            "workflows start lead - --run-id=coordinator-lead-3 --timeout-ms 5000",
        ]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_the_kits_own_override_is_refused_and_is_not_a_way_past(self):
        """`workflows event RUN EVENT --override JSON` moves a run past a refused check: on a lead's or the coordinator's run it is refused like any other event."""
        override = "'{\"state_visit\": 1, \"owner\": \"x\", \"reason\": \"y\"}'"
        for text in ["workflows event %s go --override %s" % (LEAD, override), "workflows event --override %s %s go" % (override, LEAD), "workflows event %s go --override={}" % LEAD,
                     "workflows --json event coordinator-lead go --override %s" % override]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_the_catalog_does_not_matter_only_the_id(self):
        for text in ["workflows --database /scratch/x.db event %s go" % LEAD, "workflows --database=/scratch/x.db terminate %s" % LEAD]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_a_flag_the_table_lacks_cannot_hide_the_id(self):
        """An unknown flag may take the next word, so the id cannot be placed: a lead's or the coordinator's id anywhere in a write command refuses it."""
        for text in ["workflows --weird event --run-id=%s go" % LEAD, "workflows --weird terminate --run-id=%s" % LEAD, "workflows start --weird --run-id=%s p '{}'" % LEAD,
                     "workflows --weird event %s go" % LEAD, "workflows --weird x event %s go" % LEAD, "workflows event --weird %s go" % LEAD,
                     "workflows event --weird x %s go" % LEAD, "workflows terminate --weird=1 %s" % LEAD, "workflows start --weird x p '{}' --run-id %s" % LEAD]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_an_id_the_hook_cannot_read_is_refused_and_says_so(self):
        for text in ["workflows event $RUN go", "workflows event \"$RUN\" go", "workflows event ${RUN} go", "workflows terminate $(cat run.id)", "workflows append `cat id` n '{}'",
                     "workflows event lead-* go", "workflows event lead-a-$N go", "workflows --json event $RUN go", "workflows event --view full --run-id=$RUN go", "workflows --weird event --run-id=$RUN go", "workflows start p '{}' --run-id \"$RUN\"", "RUN=lead-a-1; workflows event $RUN go"]:
            with self.subTest(text=text):
                found = verdict(text)
                self.assertEqual(found[0] if found else None, "bash_engine")
                self.assertIn("cannot tell", found[1])
                self.assertIn("Write the run id out", found[1])
        found = bash_rules.refusal("workflows event $RUN go", base.ctx())
        self.assertEqual(found[1].log, {"reason": "run id not readable", "run_kind": "unread"})

    def test_through_mise_the_other_rules_see_the_command_too(self):
        self.assertIsNotNone(verdict("mise exec -- git stash"))
        self.assertIsNotNone(verdict("mise exec -c 'git stash'"))
        self.assertIsNone(verdict("mise exec -- git stash list"))


class RefusalText(unittest.TestCase):
    """What a refusal says: the command to use, and the one-use way past."""

    def test_each_refusal_names_the_command_to_use_for_the_verb(self):
        """`start` and `terminate` name the coordinator's enrol and retire commands. `append` and `event` have no command in the plan: the text says so rather than invent one."""
        fixes = {"start": "coordinator workflow enrol NAME", "terminate": "coordinator workflow retire NAME", "append": "No command makes this move by hand", "event": "No command makes this move by hand"}
        runs = {"lead": "lead-a-1", "coordinator": "coordinator-lead"}
        for kind in runs:
            for verb, fix in fixes.items():
                template = next(t for v, t in WRITES if v == verb)
                with self.subTest(kind=kind, verb=verb):
                    self.assertIn(fix, verdict(template % runs[kind])[1])

    def test_the_refusal_names_the_way_past_with_a_reason(self):
        message = verdict("workflows event lead-a-1 go")[1]
        self.assertIn("BASH_ENGINE_OVERRIDE='<why>' workflows event", message)
        self.assertIn("each command needs its own", message)
        self.assertIn("logged", message)

    def test_a_refusal_names_the_run_and_the_kind_of_run(self):
        self.assertIn("a lead's run", verdict("workflows terminate lead-a-1")[1])
        self.assertIn("the coordinator's run", verdict("workflows terminate coordinator-lead")[1])


class NotBuilt(unittest.TestCase):
    """A refusal that names `coordinator workflow enrol` or `coordinator workflow retire` says they are not built yet and that the way past today is the override on that one command."""
    SAYS = "`coordinator workflow enrol` and `coordinator workflow retire` are not built yet"

    def test_every_refusal_says_so_and_names_the_way_past(self):
        for text in ["workflows event lead-a-1 go", "workflows append lead-a-1 note '{}'", "workflows start lead - --run-id lead-a-1", "workflows terminate lead-a-1",
                     "workflows event coordinator-lead go", "workflows terminate coordinator-lead-2", "workflows event $RUN go", "workflows terminate $RUN"]:
            with self.subTest(text=text):
                message = verdict(text)[1]
                self.assertIn(self.SAYS, message)
                self.assertIn("the way past is `BASH_ENGINE_OVERRIDE='<why>'` on that one command", message)

    def test_the_sentence_is_one_constant_and_an_empty_one_removes_it(self):
        was = bash_rules.ENGINE_NOT_BUILT
        try:
            bash_rules.ENGINE_NOT_BUILT = ()
            for text in ["workflows event lead-a-1 go", "workflows event $RUN go"]:
                self.assertNotIn("not built yet", verdict(text)[1])
        finally:
            bash_rules.ENGINE_NOT_BUILT = was
        self.assertIn("not built yet", verdict("workflows event lead-a-1 go")[1])


class Allowed(unittest.TestCase):
    def test_the_same_writes_on_other_runs(self):
        """A `change` run carries no marker: the rule does not judge it. Ids that only look close are not a lead's or the coordinator's run."""
        for run in ["change-46", "run-1234", "lean-change-20261127", "6f1c2b9e", "lead-a-b", "lead-a-", "lead-a", "lead-1", "lead--1", "leader-1", "xlead-a-1", "lead-a-1x",
                    "lead-a-1/", "mylead-a-1", "coordinator", "coordinator-", "coordinator-x", "coordinator-foo-1", "coordinator-loop-1", "coordinator-leader", "coordinator-lead-", "coordinator-lead-x", "coordinator-lead-1x", "coordinator-lead/", "coordinator-leads-1", "coordinators-1", "xcoordinator-lead", "mycoordinator-lead-2", "Coordinator-lead", "a-lead-a-1", "Lead-a-1", "Coordinator-1"]:
            for verb, template in WRITES:
                with self.subTest(run=run, verb=verb):
                    self.assertFalse(refused(template % run), template % run)

    def test_the_trap_of_a_prefix_match(self):
        """`lead-a-` is a prefix of the workstream named `a-b`'s run `lead-a-b-1`, but the id `lead-a-b` with no number is no run of a lead."""
        self.assertFalse(refused("workflows terminate lead-a-b"))
        self.assertTrue(refused("workflows terminate lead-a-b-1"))

    def test_reads_on_a_lead_run_and_on_the_coordinator_run(self):
        for run in ["lead-a-1", "coordinator-lead"]:
            for text in ["workflows list", "workflows list --label %s" % run, "workflows list --lifecycle active --workflow lead", "workflows show %s" % run,
                         "workflows show %s --view full" % run, "workflows show --view status %s" % run, "workflows --json view", "workflows view --json", "workflows history %s" % run,
                         "workflows --database /x.db history %s" % run, "workflows read %s --kind history" % run, "workflows read --database /x.db %s --kind context --limit 5" % run,
                         "workflows --help", "workflows show --help", "workflows", "workflows bogus %s" % run, "workflows terminate --help",
                         "mise exec -- workflows show %s" % run, "sh -c 'workflows history %s'" % run, "workflows show $RUN", "workflows history \"$RUN\"",
                         "workflows --weird show %s" % run, "workflows show --weird %s" % run, "workflows -- show %s" % run]:
                with self.subTest(text=text):
                    self.assertFalse(refused(text))

    def test_a_write_that_names_no_id_has_none_to_judge(self):
        for text in ["workflows start lean-change '{}'", "workflows start lean-change '{}' --label label", "workflows terminate", "workflows event", "workflows append",
                     "echo lead-a-1 | xargs workflows terminate"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))

    def test_the_id_as_data_or_as_text_is_not_the_run(self):
        for text in ["workflows append change-1 note '{\"run\":\"lead-a-1\"}'", "workflows event change-1 go --override '{\"state_visit\":1,\"owner\":\"lead-a-1\",\"reason\":\"y\"}'",
                     "workflows terminate change-1 lead-a-1", "workflows start p '{\"run\":\"lead-a-1\"}' --run-id change-2", "workflows start lead-a-1 '{}'",
                     "echo workflows event lead-a-1 go", "grep 'workflows terminate lead-a-1' notes.md", "git commit -m \"workflows event lead-a-1\"", "cat workflows event lead-a-1",
                     "ls lead-a-1", "mise exec -- echo workflows terminate lead-a-1", "workflows-wrapper event lead-a-1 go", "my-workflows event lead-a-1 go"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))

    def test_the_retired_loop_engine_command_is_not_judged(self):
        for text in ["loop-engine terminate lead-a-1", "loop-engine event coordinator-loop-1 go", "loop-engine start p '{}' --id lead-a-1"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))

    def test_the_coordinators_own_commands(self):
        for text in ["coordinator workflow enrol ship-it", "coordinator workflow retire ship-it", "coordinator workflow retire --all", "coordinator workflow list"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))


class WayPast(unittest.TestCase):
    """`BASH_ENGINE_OVERRIDE='<why>'` on the command: one command, a reason, a log line."""

    def notes(self, text, **kw):
        seen = []
        ctx = bash_rules.Context(**dict(base.ctx(**kw)._asdict(), platform="linux", note=lambda rule, matched, extra: seen.append((rule, matched, extra))))
        return bash_rules.refusal(text, ctx), seen

    def test_a_reason_on_the_command_takes_the_refusal_and_is_noted_once(self):
        for text in ["BASH_ENGINE_OVERRIDE='the catch-up cannot repair this claim' workflows event %s go" % LEAD, "BASH_ENGINE_OVERRIDE=why workflows event %s go" % LEAD,
                     "env BASH_ENGINE_OVERRIDE=why workflows event %s go" % LEAD, "sh -c \"BASH_ENGINE_OVERRIDE=why workflows event %s go\"" % LEAD,
                     "mise exec -- env BASH_ENGINE_OVERRIDE=why workflows event %s go" % LEAD, "A=1 BASH_ENGINE_OVERRIDE=why B=2 workflows event %s go" % LEAD,
                     "BASH_ENGINE_OVERRIDE=why workflows terminate coordinator-lead", "BASH_ENGINE_OVERRIDE=why workflows start p '{}' --run-id %s" % LEAD,
                     "BASH_ENGINE_OVERRIDE=why workflows event $RUN go"]:
            with self.subTest(text=text):
                found, seen = self.notes(text)
                self.assertIsNone(found)
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0][0], "bash_engine")
                self.assertEqual(seen[0][2]["reason"], "override")

    def test_the_note_carries_the_why_and_the_kind_of_run_not_the_id(self):
        _, seen = self.notes("BASH_ENGINE_OVERRIDE='cannot repair' workflows append %s note '{}'" % LEAD)
        self.assertEqual(seen, [("bash_engine", "workflows append", {"reason": "override", "why": "cannot repair", "run_kind": "lead"})])
        _, seen = self.notes("BASH_ENGINE_OVERRIDE='x' workflows terminate coordinator-lead-2")
        self.assertEqual(seen[0][2]["run_kind"], "coordinator")
        _, seen = self.notes("BASH_ENGINE_OVERRIDE=" + "w" * 500 + " workflows event %s go" % LEAD)
        self.assertEqual(len(seen[0][2]["why"]), 300)

    def test_no_reason_is_no_way_past(self):
        for text in ["BASH_ENGINE_OVERRIDE= workflows event %s go" % LEAD, "BASH_ENGINE_OVERRIDE='' workflows event %s go" % LEAD, "BASH_ENGINE_OVERRIDE='  ' workflows event %s go" % LEAD]:
            with self.subTest(text=text):
                found, seen = self.notes(text)
                self.assertIsNotNone(found)
                self.assertEqual(seen, [])

    def test_a_value_that_is_not_on_the_command_is_not_a_way_past(self):
        for text in ["export BASH_ENGINE_OVERRIDE=why; workflows event %s go" % LEAD, "BASH_ENGINE_OVERRIDE=why; workflows event %s go" % LEAD,
                     "BASH_ENGINE_OVERRIDE=why\nworkflows event %s go" % LEAD, "echo BASH_ENGINE_OVERRIDE=why workflows event %s go; workflows event %s go" % (LEAD, LEAD),
                     "workflows event %s go BASH_ENGINE_OVERRIDE=why" % LEAD]:
            with self.subTest(text=text):
                found, seen = self.notes(text)
                self.assertIsNotNone(found)
                self.assertEqual(seen, [])
        found, seen = self.notes("workflows event %s go" % LEAD, env={"BASH_ENGINE_OVERRIDE": "why"})  # the hook's own environment: an exported value would outlive the command
        self.assertIsNotNone(found)
        self.assertEqual(seen, [])

    def test_one_command_is_one_use(self):
        found, seen = self.notes("BASH_ENGINE_OVERRIDE=why workflows event %s go && workflows event %s go" % (LEAD, LEAD))
        self.assertEqual(found[0], "bash_engine")
        self.assertEqual(seen, [])  # a refused command is not run, so the way past on its first half is not used and not logged

    def test_an_override_is_not_logged_when_another_rule_refuses_the_command(self):
        found, seen = self.notes("BASH_ENGINE_OVERRIDE=why workflows event %s go; git stash" % LEAD)
        self.assertIsNotNone(found)
        self.assertEqual(seen, [])

    def test_the_override_does_not_reach_another_rule(self):
        self.assertIsNotNone(verdict("BASH_ENGINE_OVERRIDE=why workflows event lead-a-1 go; git stash"))
        self.assertIsNone(verdict("BASH_ENGINE_OVERRIDE=why workflows event lead-a-1 go"))

    def test_nothing_is_noted_when_the_command_needed_no_way_past(self):
        for text in ["BASH_ENGINE_OVERRIDE=why workflows event change-1 go", "BASH_ENGINE_OVERRIDE=why workflows show lead-a-1"]:
            with self.subTest(text=text):
                found, seen = self.notes(text)
                self.assertIsNone(found)
                self.assertEqual(seen, [])


class RealHook(unittest.TestCase):
    """The real script in a temp copy: the exit code, the message on stderr and the guard log."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hooks = Path(cls.tmp) / "hooks"
        cls.hooks.mkdir()
        for name in ("refuse_pattern_kill.py", "bash_rules.py"):
            shutil.copy(HOOKS / name, cls.hooks / name)
        cls.log = Path(cls.tmp) / "guard.jsonl"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.log.unlink(missing_ok=True)

    def run_hook(self, command, tool="Bash"):
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
        env["AGENT_HARNESS_GUARD_LOG"] = str(self.log)
        payload = {"tool_name": tool, "cwd": self.tmp, "tool_input": {"command": command}}
        return subprocess.run([sys.executable, str(self.hooks / "refuse_pattern_kill.py")], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_refusal_exits_2_names_the_command_and_writes_one_line_without_the_id(self):
        run = self.run_hook("workflows terminate lead-private-name-7 'a reason with a secret'")
        self.assertEqual(run.returncode, 2)
        self.assertIn("refused in agent sessions", run.stderr)
        self.assertIn("coordinator workflow retire NAME", run.stderr)
        (line,) = self.lines()
        self.assertEqual((line["action"], line["rule"], line["matched"], line["reason"], line["run_kind"]), ("refuse", "bash_engine", "workflows terminate", "write on a lead run", "lead"))
        self.assertNotIn("private-name", json.dumps(line))
        self.assertNotIn("secret", json.dumps(line))

    def test_a_refusal_for_an_id_the_hook_cannot_read_logs_the_command_name_and_no_id(self):
        run = self.run_hook("workflows event $RUN go")
        self.assertEqual(run.returncode, 2)
        (line,) = self.lines()
        self.assertEqual((line["action"], line["matched"], line["reason"], line["run_kind"]), ("refuse", "workflows event", "run id not readable", "unread"))
        self.assertNotIn("RUN", json.dumps(line))

    def test_the_way_past_runs_the_command_and_writes_one_override_line_with_the_why(self):
        run = self.run_hook("BASH_ENGINE_OVERRIDE='catch-up cannot repair this claim' workflows event lead-a-1 go")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        (line,) = self.lines()
        self.assertEqual((line["action"], line["rule"], line["matched"], line["reason"], line["why"], line["run_kind"]),
                         ("override", "bash_engine", "workflows event", "override", "catch-up cannot repair this claim", "lead"))
        self.assertNotIn("lead-a-1", json.dumps(line))

    def test_a_read_and_a_change_run_write_nothing_to_the_log(self):
        for command in ["workflows show lead-a-1", "workflows history coordinator-lead", "workflows event change-9 go", "workflows list"]:
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 0)
        self.assertEqual(self.lines(), [])

    def test_the_monitor_tool_is_held_to_it_too(self):
        self.assertEqual(self.run_hook("workflows event lead-a-1 go", tool="Monitor").returncode, 2)

    def test_an_error_inside_the_rule_lets_the_command_run(self):
        broken = Path(self.tmp) / "broken"
        broken.mkdir()
        shutil.copy(HOOKS / "refuse_pattern_kill.py", broken / "refuse_pattern_kill.py")
        (broken / "bash_rules.py").write_text("raise RuntimeError('broken')\n")
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
        run = subprocess.run([sys.executable, str(broken / "refuse_pattern_kill.py")], input=json.dumps({"tool_input": {"command": "workflows event lead-a-1 go"}}),
                             capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(run.returncode, 0)


if __name__ == "__main__":
    unittest.main()
