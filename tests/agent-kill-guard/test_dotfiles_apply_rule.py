"""The apply rule of bash_rules.py: in an agent session a command that puts an untested dotfiles commit on the machine is refused and names `dotfiles-apply`.

Most cases call bash_rules.refusal with a Context (pure). The exit code, the stderr message and the guard log go through the real hook script in a temp copy.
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

HOME = "/home/agent"
SOURCE = HOME + "/.local/share/chezmoi"
SCRIPT = SOURCE + "/run_once_after_69_retire_research_mise_install.sh"
WORK = "axon-work-computer"


def verdict(text, profile="personal", cwd="/work", notes=None, home=HOME):
    ctx = bash_rules.Context(**dict(base.ctx(profile=profile, env={"HOME": home}, cwd=cwd)._asdict(), platform="linux", note=(lambda *a: notes.append(a)) if notes is not None else None))
    found = bash_rules.refusal(text, ctx)
    return (found[0], str(found[1])) if found else None


def refused(text, **kw):
    found = verdict(text, **kw)
    return found is not None and found[0] == "apply"


class ApplyRefused(unittest.TestCase):
    def test_a_chezmoi_command_that_applies_in_any_spelling(self):
        for text in ["chezmoi apply", "chezmoi apply ~/.zshrc", "chezmoi -v apply", "chezmoi apply -v --force", "chezmoi apply --dry-run=false", "chezmoi apply --dry-run=F",
                     "chezmoi update", "chezmoi update --dry-run", "chezmoi init --apply", "chezmoi init -a user/dotfiles", "chezmoi init --branch main -a",
                     "chezmoi --source ~/x --destination ~ apply", "chezmoi -S ~/x apply", "sh -c 'chezmoi apply'", "mise exec -- chezmoi apply", "cd /tmp && chezmoi apply",
                     "chezmoi apply -D /tmp/scratch", "HOME=/tmp/scratch chezmoi apply"]:
            with self.subTest(text=text):
                found = verdict(text)
                self.assertEqual(found[0] if found else None, "apply")
                self.assertIn("dotfiles-apply", found[1])
                self.assertIn("DOTFILES_APPLY_OVERRIDE", found[1])

    def test_a_flag_the_table_lacks_is_refused_and_names_the_row(self):
        found = verdict("chezmoi --no-such-flag apply")
        self.assertEqual(found[0], "apply")
        self.assertIn("--no-such-flag", found[1])

    def test_the_work_profile_is_refused_without_naming_a_command_that_is_not_installed_there(self):
        found = verdict("chezmoi apply", profile=WORK)
        self.assertEqual(found[0], "apply")
        self.assertNotIn("dotfiles-apply", found[1])
        self.assertIn("DOTFILES_APPLY_OVERRIDE", found[1])

    def test_another_profile_is_not_judged(self):
        self.assertIsNone(verdict("chezmoi apply", profile="termux"))


class ScriptRefused(unittest.TestCase):
    def test_a_run_script_of_the_source_started_by_hand(self):
        for text, cwd in [("sh " + SCRIPT, "/work"), ("bash " + SCRIPT, "/work"), ("zsh -x " + SCRIPT, "/work"), (". " + SCRIPT, "/work"), ("source " + SCRIPT, "/work"),
                          (SCRIPT, "/work"), ("sh ~/.local/share/chezmoi/run_once_after_69_retire_research_mise_install.sh", "/work"), ("sh $HOME/.local/share/chezmoi/run_x.sh", "/work"),
                          ("sh ./run_x.sh", SOURCE), ("sh run_x.sh", SOURCE), ("sudo sh " + SCRIPT, "/work"), ("python3 " + SOURCE + "/run_x.py", "/work")]:
            with self.subTest(text=text):
                found = verdict(text, cwd=cwd)
                self.assertEqual(found[0] if found else None, "apply")

    def test_a_script_run_after_a_cd_into_the_source(self):
        self.assertTrue(refused("cd ~/.local/share/chezmoi && sh ./run_x.sh"))

    def test_other_files_and_other_directories_pass(self):
        for text in ["cat " + SCRIPT, "sh " + SOURCE + "/not_a_run_script.sh", "sh /work/dotfiles/run_x.sh", "sh " + HOME + "/git/dotfiles/run_once_after_69_x.sh",
                     "chezmoi execute-template < " + SCRIPT, "ls " + SOURCE, "sh ./run_x.sh"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))


class GitRefused(unittest.TestCase):
    PLACES = ["cd ~/.local/share/chezmoi && git %s", "git -C ~/.local/share/chezmoi %s", "git -C " + SOURCE + " %s", "git --git-dir=" + SOURCE + "/.git %s",
              "git --work-tree=" + SOURCE + " %s", "cd /tmp && git -C $HOME/.local/share/chezmoi %s"]

    def test_the_four_commands_in_the_source_in_every_way_of_naming_it(self):
        for place in self.PLACES:
            for command in ["pull", "merge --ff-only abcdef1", "merge origin/main", "checkout main", "checkout -- .", "reset --hard origin/main", "pull --ff-only"]:
                text = place % command
                with self.subTest(text=text):
                    self.assertTrue(refused(text))

    def test_the_real_past_case_a_fast_forward_of_the_source_checkout(self):
        found = verdict("git -C ~/.local/share/chezmoi merge --ff-only 4928fd53")
        self.assertEqual(found[0], "apply")

    def test_git_run_through_chezmoi(self):
        for text in ["chezmoi git pull", "chezmoi git -- pull", "chezmoi git -- merge --ff-only abcdef1", "chezmoi git checkout main", "chezmoi git -- reset --hard"]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_a_git_option_the_table_lacks_in_the_source_is_refused_and_names_it(self):
        found = verdict("git -C ~/.local/share/chezmoi --no-such-option pull")
        self.assertEqual(found[0], "apply")
        self.assertIn("--no-such-option", found[1])

    def test_reads_and_other_checkouts_pass(self):
        for text in ["git -C ~/.local/share/chezmoi fetch", "git -C ~/.local/share/chezmoi worktree add /tmp/w origin/main", "git -C ~/.local/share/chezmoi log -3", "git -C ~/.local/share/chezmoi status",
                     "git -C ~/.local/share/chezmoi diff", "chezmoi git status", "chezmoi git -- log", "git pull", "git -C ~/git/dotfiles pull", "git -C /tmp/w merge --ff-only abcdef1",
                     "cd ~/git/dotfiles && git checkout main"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))


class UpdateRefused(unittest.TestCase):
    def test_dotfiles_update_names_the_apply_command(self):
        for text in ["dotfiles-update", "dotfiles-update --no-pull", "sh -c 'dotfiles-update'", "~/.local/bin/dotfiles-update"]:
            with self.subTest(text=text):
                found = verdict(text)
                self.assertEqual(found[0] if found else None, "apply")
                self.assertIn("dotfiles-apply", found[1])


class WayPast(unittest.TestCase):
    COMMANDS = ["chezmoi apply", "chezmoi update", "dotfiles-update", "sh " + SCRIPT, "git -C ~/.local/share/chezmoi merge --ff-only abcdef1"]

    def test_a_reason_on_the_command_takes_the_refusal_and_is_noted_once_with_the_why(self):
        for command in self.COMMANDS:
            for text in ["DOTFILES_APPLY_OVERRIDE='the gate is down and the fix is urgent' " + command, "env DOTFILES_APPLY_OVERRIDE=why " + command, "sh -c \"DOTFILES_APPLY_OVERRIDE=why %s\"" % command]:
                with self.subTest(text=text):
                    seen = []
                    self.assertIsNone(verdict(text, notes=seen))
                    self.assertEqual(len(seen), 1)
                    self.assertEqual(seen[0][0], "apply")
                    self.assertEqual(seen[0][2]["reason"], "override")
                    self.assertTrue(seen[0][2]["why"])

    def test_no_reason_and_a_reason_that_is_not_on_the_command_are_no_way_past(self):
        for text in ["DOTFILES_APPLY_OVERRIDE= chezmoi apply", "DOTFILES_APPLY_OVERRIDE='  ' chezmoi apply", "export DOTFILES_APPLY_OVERRIDE=why; chezmoi apply", "DOTFILES_APPLY_OVERRIDE=why; chezmoi apply",
                     "DOTFILES_APPLY_OVERRIDE=why chezmoi diff && chezmoi apply", "chezmoi apply DOTFILES_APPLY_OVERRIDE=why"]:
            with self.subTest(text=text):
                seen = []
                self.assertIsNotNone(verdict(text, notes=seen))
                self.assertEqual(seen, [])
        self.assertTrue(refused("chezmoi apply", cwd="/work") and bash_rules.refusal("chezmoi apply", bash_rules.Context(**dict(base.ctx(env={"HOME": HOME, "DOTFILES_APPLY_OVERRIDE": "why"})._asdict(), platform="linux"))))

    def test_a_command_that_needed_no_way_past_is_not_noted_and_another_rule_still_refuses(self):
        seen = []
        self.assertIsNone(verdict("DOTFILES_APPLY_OVERRIDE=why chezmoi diff", notes=seen))
        self.assertEqual(seen, [])
        self.assertIsNotNone(verdict("DOTFILES_APPLY_OVERRIDE=why chezmoi apply; git stash", notes=seen))
        self.assertEqual(seen, [])


class StillAllowed(unittest.TestCase):
    def test_dotfiles_apply_itself_in_any_form(self):
        for text in ["dotfiles-apply", "dotfiles-apply --contains abcdef1 ~/.zshrc", "dotfiles-apply --whole-commit --contains abcdef1", "dotfiles-apply --dry-run", "dotfiles-apply --help",
                     "~/.local/bin/dotfiles-apply --contains abcdef1"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))

    def test_a_dry_run_and_the_read_only_chezmoi_commands(self):
        for text in ["chezmoi apply -n", "chezmoi apply --dry-run -v", "chezmoi -n apply", "chezmoi apply --dry-run=true", "chezmoi init", "chezmoi init user/dotfiles --branch main", "chezmoi init --apply --dry-run",
                     "chezmoi diff", "chezmoi status", "chezmoi managed", "chezmoi verify", "chezmoi source-path", "chezmoi dump-config", "chezmoi data", "chezmoi cat ~/.zshrc"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))

    def test_an_apply_into_a_scratch_destination_that_runs_no_script(self):
        for text in ["chezmoi apply -D ~/.cache/scratch -x scripts", "chezmoi apply --destination=/home/agent/.cache/s --exclude=scripts", "chezmoi apply --destination /home/agent/.cache/s --exclude=files,scripts",
                     "HOME=/home/agent/.cache/s chezmoi apply --exclude=scripts", "HOME=/home/agent/.cache/s chezmoi apply -D /home/agent/.cache/s -x scripts ~/.zshrc", "chezmoi --destination /var/tmp/s apply -x scripts"]:
            with self.subTest(text=text):
                self.assertFalse(refused(text))

    def test_a_scratch_apply_that_runs_a_script_or_cannot_be_read_is_refused(self):
        for text in ["chezmoi apply -D ~/.cache/scratch", "chezmoi apply -D ~/.cache/scratch -x templates", "chezmoi apply -D $SCRATCH -x scripts", "HOME=$SCRATCH chezmoi apply -x scripts",
                     "HOME=/home/agent/.cache/s chezmoi apply -D ~ -x scripts",
                     "chezmoi apply -D ~/.cache/s -x scripts -x templates", "chezmoi apply -D ~/.cache/s -x scripts,noscripts", "chezmoi apply -D ~/.cache/s -x scripts --exclude=", "chezmoi apply --init -D ~/.cache/s -x scripts",
                     "chezmoi apply -D /proc/self/cwd -x scripts", "chezmoi apply -D /dev/fd/3 -x scripts", "HOME=/proc/self/cwd chezmoi apply -x scripts",
                     "chezmoi apply -D ~/.cache/s -x scripts,noall", "chezmoi apply -D ~/.cache/s -x all", "chezmoi apply -D ~/.cache/s -x notemplates", "chezmoi apply -D ~/.cache/s -x scripts,bogus"]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_a_destination_that_is_the_real_home_is_refused_in_any_spelling(self):
        for text in ["chezmoi apply -D /home/agent -x scripts", "chezmoi apply -D /home/agent/ -x scripts", "chezmoi apply -D ~ -x scripts", "chezmoi apply -D $HOME -x scripts",
                     "chezmoi apply -D /home/agent/.cache/.. -x scripts", "chezmoi apply -D /home/agent/./ -x scripts", "HOME=/home/agent chezmoi apply -x scripts"]:
            with self.subTest(text=text):
                self.assertTrue(refused(text))

    def test_a_symlink_to_the_real_home_is_refused_and_one_to_a_scratch_directory_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            real, scratch = os.path.join(tmp, "home"), os.path.join(tmp, "home", ".cache", "scratch")
            os.makedirs(scratch)
            os.symlink(real, os.path.join(tmp, "link-to-home"))
            os.symlink(scratch, os.path.join(tmp, "link-to-scratch"))
            for place, expected in [(real + "/", True), (tmp + "/link-to-home", True), (tmp + "/link-to-home/", True), (scratch, False), (tmp + "/link-to-scratch", False)]:
                with self.subTest(place=place):
                    found = verdict("chezmoi apply -D %s -x scripts" % place, home=real)
                    self.assertEqual(bool(found and found[0] == "apply"), expected)


class RealHook(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hooks = Path(cls.tmp) / "hooks"
        cls.hooks.mkdir()
        for name in ("refuse_pattern_kill.py", "bash_rules.py"):
            shutil.copy(HOOKS / name, cls.hooks / name)
        (cls.hooks / "profile").write_text("personal\n")
        cls.log = Path(cls.tmp) / "guard.jsonl"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.log.unlink(missing_ok=True)

    def run_hook(self, command):
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
        env.update(AGENT_HARNESS_GUARD_LOG=str(self.log), HOME=self.tmp)
        payload = {"tool_name": "Bash", "cwd": self.tmp, "tool_input": {"command": command}}
        return subprocess.run([sys.executable, str(self.hooks / "refuse_pattern_kill.py")], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)

    def lines(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_bare_apply_exits_2_names_the_command_and_writes_one_line(self):
        run = self.run_hook("chezmoi apply ~/.zshrc")
        self.assertEqual(run.returncode, 2)
        self.assertIn("dotfiles-apply", run.stderr)
        (line,) = self.lines()
        self.assertEqual((line["action"], line["rule"], line["matched"], line["reason"]), ("refuse", "apply", "chezmoi apply", "applies an untested commit"))
        self.assertNotIn(".zshrc", json.dumps(line))

    def test_a_script_of_the_source_run_by_hand_is_refused_from_the_hooks_home(self):
        run = self.run_hook("sh %s/.local/share/chezmoi/run_once_after_69_retire_research_mise_install.sh" % self.tmp)
        self.assertEqual(run.returncode, 2)
        (line,) = self.lines()
        self.assertEqual((line["rule"], line["matched"]), ("apply", "run_* script by hand"))

    def test_the_way_past_runs_the_command_and_writes_one_override_line_with_the_why(self):
        run = self.run_hook("DOTFILES_APPLY_OVERRIDE='the gate cannot answer and the machine is broken' chezmoi apply")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        (line,) = self.lines()
        self.assertEqual((line["action"], line["rule"], line["matched"], line["reason"], line["why"]),
                         ("override", "apply", "chezmoi apply", "override", "the gate cannot answer and the machine is broken"))

    def test_a_harmless_command_writes_nothing(self):
        for command in ["chezmoi diff", "dotfiles-apply --dry-run", "git -C %s/.local/share/chezmoi fetch" % self.tmp]:
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 0)
        self.assertEqual(self.lines(), [])


if __name__ == "__main__":
    unittest.main()
