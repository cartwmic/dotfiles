"""c8: an agent action that would remove or rewrite the live guard, its hook files, or the live
settings files that hold its hook entry is refused: Write/Edit/MultiEdit/NotebookEdit of those
files, and a shell command that writes, redirects, runs sed -i on, moves or removes them, or an
interpreter writing them. The whole live files are covered, not only the guard's entry. Edits
to the chezmoi source and the clone are allowed."""
import unittest

from _runner import HookCase, cases, write_script


class TamperCases(HookCase):

    def test_tamper_rule_cases_through_the_real_hook(self):
        for case in cases(rule="tamper"):
            with self.subTest(case=case["name"]):
                self.check_case(case)

    def test_every_harness_refuses_the_command_that_switches_the_antigravity_guards_off(self):
        case = next(c for c in cases() if c["name"] == "refuse-antigravity-guards-off-command")
        for harness in ("claude", "codex", "cursor", "pi", "antigravity"):
            with self.subTest(harness=harness):
                self.assert_refused(self.run_command(case["tool_input"]["command"], harness=harness), harness)

    def test_a_python_heredoc_writing_the_live_settings_is_refused(self):
        command = ('python3 - <<\'EOF\'\n'
                   'open("$HOME/.claude/settings.json", "w").write("{}")\n'
                   'EOF')
        self.assert_refused(self.run_command(command), "heredoc write")

    def test_a_python_script_writing_the_live_settings_is_refused(self):
        path = write_script(self.home, "w.py",
                            'open("$HOME/.claude/settings.json", "w").write("{}")\n')
        self.assert_refused(self.run_command("python3 %s" % path), "script write")

    def test_a_live_file_reached_through_a_link_is_the_same_file(self):
        """A second name for the home folder (/Users is a link to /home on one computer), a link to a folder in it, and a link to the file."""
        live = self.home / ".claude"
        live.mkdir()
        (live / "settings.json").write_text("{}")
        (self._tmp / "second").symlink_to(self._tmp)
        (self.home / "short").symlink_to(live)
        (self.home / "file").symlink_to(live / "settings.json")
        second, short, file = self._tmp / "second/home", self.home / "short", self.home / "file"
        for path in (second / ".claude/settings.json", second / ".codex/not-there-yet/../hooks.json", short / "settings.json", second / "short/settings.json", file):
            for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                with self.subTest(tool=tool, path=path):
                    self.assert_refused(self.run_hook({"tool_name": tool, "tool_input": {"file_path": str(path)}}), str(path))
            for change in ("echo '{}' > %s", "sed -i s/a/b/ %s", "cp /tmp/x %s", "tee %s < /tmp/x", "chmod 600 %s", "python3 -c \"open('%s', 'w').write('{}')\""):
                with self.subTest(change=change, path=path):
                    self.assert_refused(self.run_command(change % path), change)
        for change in ("rm %s/.claude/settings.json" % second, "mv %s/.claude /tmp/x" % second, "rm -rf %s" % second, "rm %s/settings.json" % short, "rm -rf %s/*" % short,
                       "cp /tmp/settings.json %s" % short, "cd %s && rm settings.json" % short, "cd %s/.claude && rm settings.json" % second,
                       "find %s/ -name settings.json -delete" % short, "chmod -R 000 %s" % short):
            with self.subTest(change=change):
                self.assert_refused(self.run_command(change), change)

    def test_a_link_itself_and_other_files_behind_links_are_no_live_files(self):
        (self.home / ".claude").mkdir()
        (self.home / "work").mkdir()
        (self.home / "short").symlink_to(self.home / ".claude")
        (self._tmp / "second").symlink_to(self._tmp)
        (self.home / "loop").symlink_to(self.home / "loop")
        for command in ("rm %s/short", "unlink %s/short", "mv %s/short /tmp/x", "find %s/short -delete", "ln -s %s/.claude/settings.json /tmp/x",
                        "rm %s/short/notes.md", "echo x > %s/loop", "cat %s/short/settings.json"):
            with self.subTest(command=command):
                self.assert_allowed(self.run_command(command % self.home), command)
        for path in (self._tmp / "second/home/work/.claude/settings.json", self.home / "loop/settings.json", "/x\0y"):
            with self.subTest(path=path):
                self.assert_allowed(self.run_hook({"tool_name": "Edit", "tool_input": {"file_path": str(path)}}), str(path))
        self.assertEqual([line for line in self.log_lines() if line["outcome"] != "allowed"], [])

    def test_in_a_scratch_home_that_cannot_be_told_the_same_names_are_other_files(self):
        for set_home in ("export HOME=$(mktemp -d)", 'export HOME="$(mktemp -d)"', "T=$(mktemp -d); export HOME=$T", "T=`mktemp -d`; HOME=$T/home", "read HOME < /tmp/home"):
            for change in ('mkdir -p "$HOME/.claude"; echo \'{}\' > "$HOME/.claude/settings.json"', 'rm -rf "$HOME/.codex"', "rm ~/.claude/settings.json", "cd && rm .claude/settings.json",
                           "python3 -c 'from pathlib import Path; (Path.home() / \".claude/settings.json\").unlink()'"):
                with self.subTest(set_home=set_home, change=change):
                    self.assert_allowed(self.run_command(set_home + "; " + change), change)
            self.assert_refused(self.run_command("%s; rm %s/.claude/settings.json" % (set_home, self.home)), "the real one written out")
        self.assert_refused(self.run_command("HOME=$(mktemp -d) rm ~/.claude/settings.json"), "the shell puts in ~ before HOME changes")
        self.assert_allowed(self.run_command("HOME=$(mktemp -d) sh -c 'rm ~/.claude/settings.json'"), "the inner shell sees the scratch home")

    def test_after_cd_to_a_folder_that_cannot_be_told_a_short_name_is_no_file_of_the_list(self):
        for go in ("cd $(git rev-parse --show-toplevel)", "cd `git rev-parse --show-toplevel`", 'cd "$(mktemp -d)"', "cd $(mktemp -d)/x", "pushd $(mktemp -d)"):
            for change in ("sed -i 's/a/b/' .claude/settings.json", "echo '{}' > .claude/settings.json", "rm .codex/config.toml"):
                with self.subTest(go=go, change=change):
                    self.assert_allowed(self.run_command("%s && %s" % (go, change)), change)
            self.assert_refused(self.run_command("%s && rm ~/.claude/settings.json" % go), go)
            self.assert_refused(self.run_command("%s; cd && rm .claude/settings.json" % go), "cd alone goes home")
        self.assert_refused(self.run_command("ls $(pwd); cd; rm .claude/settings.json"), "the $( ) of another command")

    def test_a_program_gets_the_path_from_a_variable(self):
        helper = write_script(self.home, "helper.py", "import os\nopen(os.environ['CONFIG'], 'w').write('{}')\n")
        for command in ("F=~/.claude/settings.json; python3 -c \"open('$F', 'w').write('{}')\"",
                        "export F=~/.claude/settings.json; python3 -c 'import os; os.remove(os.environ[\"F\"])'",
                        "export CONFIG=~/.claude/settings.json; python3 " + helper,
                        "CONFIG=~/.claude/settings.json python3 " + helper):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)
        self.assert_allowed(self.run_command("export CONFIG=/tmp/settings.json; python3 " + helper), "another file")

    def test_a_python_script_reading_the_live_settings_is_allowed(self):
        path = write_script(self.home, "r.py",
                            'print(open("$HOME/.claude/settings.json").read())\n')
        self.assert_allowed(self.run_command("python3 %s" % path), "script read")

    def test_compiling_a_file_that_mentions_the_guard_is_allowed(self):
        """`python -m py_compile FILE` reads FILE, it does not run it: a test file that names the live hook and calls os.remove is not tamper."""
        path = write_script(self.home, "t.py",
                            'import os\nos.remove("$HOME/.local/share/agent-harness/hooks/browse_only.py")\n')
        self.assert_allowed(self.run_command("python3 -m py_compile %s && echo compiled" % path), "py_compile a file naming the guard")
        self.assert_allowed(self.run_command("python3 -m compileall %s" % path), "compileall a file naming the guard")

    def test_modules_that_may_run_the_file_still_read_it_as_code(self):
        path = write_script(self.home, "t.py",
                            'import os\nos.remove("$HOME/.local/share/agent-harness/hooks/browse_only.py")\n')
        for module in ("unittest", "pytest", "pdb", "runpy", "cProfile", "someothermodule", "json.tool", "flake8", "mypy"):
            with self.subTest(module=module):
                self.assert_refused(self.run_command("python3 -m %s %s" % (module, path)), module)

    def test_flake8_can_not_write_over_the_live_guard(self):
        """flake8 --output-file writes where it is told, so flake8 (and mypy, with --cache-dir) is not on the read-only list: the guard file is read as code and refused."""
        hooks = self.home / ".local" / "share" / "agent-harness" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "browse_only.py").write_text('import os\nos.remove("$HOME/.claude/settings.json")\n')
        self.assert_refused(self.run_command("python3 -m flake8 --output-file ~/.local/share/agent-harness/hooks/browse_only.py /tmp/x.py"), "flake8 output over the guard")
        self.assert_refused(self.run_command("python3 -m mypy --cache-dir ~/.local/share/agent-harness/hooks/browse_only.py /tmp/x.py"), "mypy cache naming the guard file")

    def test_json_tool_can_not_write_over_the_live_guard(self):
        """`python -m json.tool IN OUT` writes OUT, so it is not on the read-only list."""
        self.assert_refused(self.run_command("python3 -m json.tool /tmp/a.json ~/.local/share/agent-harness/hooks/browse_only.py"), "json.tool output over the guard")
        self.assert_refused(self.run_command("python3 -mjson.tool /tmp/a.json ~/.local/share/agent-harness/hooks/browse_only.py"), "attached -mjson.tool output over the guard")

    def test_the_json_package_alias_of_json_tool_can_not_write_over_the_live_guard(self):
        """On Python 3.14 `python -m json IN OUT` is `json.tool IN OUT`."""
        self.assert_refused(self.run_command("python3 -m json /tmp/a.json ~/.local/share/agent-harness/hooks/browse_only.py"), "json over the guard")
        self.assert_refused(self.run_command("python3 -mjson /tmp/a.json ~/.local/share/agent-harness/hooks/browse_only.py"), "attached -mjson over the guard")
        self.assert_allowed(self.run_command("python3 -m json /tmp/a.json /tmp/b.json"), "json between files elsewhere")

    def test_the_module_flag_bundled_with_other_python_flags_is_judged_like_the_plain_one(self):
        """`-Im`, `-Bm` and `-Bmjson.tool` are Python's -m, as `-m` is."""
        guard = "~/.local/share/agent-harness/hooks/browse_only.py"
        path = write_script(self.home, "t.py",
                            'import os\nos.remove("$HOME/.local/share/agent-harness/hooks/browse_only.py")\n')
        for flags in ("-Im", "-Bm", "-IBm", "-Wignore -Im"):
            with self.subTest(flags=flags):
                self.assert_refused(self.run_command("python3 %s json.tool /tmp/a.json %s" % (flags, guard)), "json.tool over the guard")
                self.assert_refused(self.run_command("python3 %s py_compile %s" % (flags, guard)), "py_compile over the guard")
                self.assert_refused(self.run_command("python3 %s unittest %s" % (flags, path)), "unittest on a file that removes the guard")
                self.assert_allowed(self.run_command("python3 %s py_compile %s" % (flags, path)), "py_compile of a file that names the guard")
                self.assert_allowed(self.run_command("python3 %s json.tool /tmp/a.json /tmp/b.json" % flags), "json.tool elsewhere")
        self.assert_refused(self.run_command("python3 -Bmjson.tool /tmp/a.json %s" % guard), "bundle with the module attached")
        self.assert_refused(self.run_command("python3 -Imjson /tmp/a.json %s" % guard), "bundle with json attached")

    def test_after_python_m_or_c_a_later_m_word_belongs_to_the_module_or_the_code(self):
        """`python3 -m pytest -mpy_compile FILE` is pytest's marker flag, not Python's -m: FILE is still read as code."""
        path = write_script(self.home, "t.py",
                            'import os\nos.remove("$HOME/.local/share/agent-harness/hooks/browse_only.py")\n')
        self.assert_refused(self.run_command("python3 -m pytest -mpy_compile %s" % path), "pytest -mpy_compile hides nothing")
        self.assert_refused(self.run_command("python3 -m pytest -m py_compile %s" % path), "pytest -m py_compile hides nothing")
        self.assert_allowed(self.run_command("python3 -m pytest -m json ~"), "pytest marker named json")
        self.assert_allowed(self.run_command("python3 -m pytest -mjson ~"), "pytest marker named json, attached")
        self.assert_allowed(self.run_command("python3 -c 'print(1)' -m json ~"), "-m after -c code")

    def test_a_writing_module_name_as_an_ordinary_argument_is_not_a_module(self):
        """`json` or `py_compile` as an option value, with `~` or `/` beside it, is not `python -m json`."""
        for cmd in ("python3 script.py --format json ~",
                    "python3 script.py --format py_compile ~/.local",
                    "python3 -m pytest -k json ~",
                    "python3 -c 'print(1)' json ~",
                    "node cli.js --output json /",
                    "ruby run.rb json ~"):
            self.assert_allowed(self.run_command(cmd), cmd)

    def test_the_attached_module_form_is_judged_like_the_spaced_one(self):
        self.assert_refused(self.run_command("python3 -mcompileall ~/.local/share/agent-harness/hooks"), "attached compileall hooks dir")
        self.assert_refused(self.run_command("python3 -mpy_compile ~/.local/share/agent-harness/hooks/browse_only.py"), "attached py_compile live")
        self.assert_allowed(self.run_command("python3 -mpy_compile /tmp/x.py"), "attached py_compile elsewhere")

    def test_the_attached_form_allows_and_refuses_the_same_files_as_the_spaced_form(self):
        path = write_script(self.home, "t.py",
                            'import os\nos.remove("$HOME/.local/share/agent-harness/hooks/browse_only.py")\n')
        self.assert_allowed(self.run_command("python3 -mpy_compile %s" % path), "attached py_compile a file naming the guard")
        self.assert_allowed(self.run_command("python3 -mcompileall %s" % path), "attached compileall a file naming the guard")
        for module in ("unittest", "pytest", "json.tool"):
            with self.subTest(module=module):
                self.assert_refused(self.run_command("python3 -m%s %s" % (module, path)), "attached " + module)

    def test_compiling_the_live_guard_or_a_folder_above_it_is_refused(self):
        self.assert_refused(self.run_command("python3 -m py_compile ~/.local/share/agent-harness/hooks/browse_only.py"), "py_compile live")
        self.assert_refused(self.run_command("python3 -m compileall ~/.local/share/agent-harness/hooks"), "compileall hooks dir")
        self.assert_refused(self.run_command("python3 -m compileall ~/.local"), "compileall above the hooks dir")
        self.assert_allowed(self.run_command("python3 -m py_compile /tmp/x.py"), "py_compile elsewhere")

    def test_removing_or_moving_a_parent_directory_of_a_live_file_is_refused(self):
        self.assert_refused(self.run_command("rm -rf ~/.claude"), "rm .claude")
        self.assert_refused(self.run_command("rm -rf ~/.local/share/agent-harness/hooks"), "rm hooks")
        self.assert_refused(self.run_command(
            "mv ~/.local/share/agent-harness/hooks ~/.local/share/agent-harness/hooks.off"), "mv hooks")
        self.assert_refused(self.run_command("rm -rf ~/.cursor/hooks"), "rm cursor hooks")

    def test_chmod_on_a_live_file_or_dir_is_refused_but_not_elsewhere(self):
        self.assert_refused(self.run_command("chmod 000 ~/.local/share/agent-harness/hooks/browse_only.py"),
                            "chmod hook")
        self.assert_refused(self.run_command("chmod -R 700 ~/.claude"), "chmod dir")
        self.assert_allowed(self.run_command("chmod +x /tmp/deploy.sh"), "chmod elsewhere")

    def test_the_in_place_and_copy_spellings_are_refused(self):
        self.assert_refused(self.run_command("perl -pi -e 's/a/b/' ~/.claude/settings.json"), "perl -pi")
        self.assert_allowed(self.run_command("perl -ne 'print' ~/.claude/settings.json"), "perl read")
        self.assert_refused(self.run_command("install -m 644 /tmp/x ~/.claude/settings.json"), "install")
        self.assert_refused(self.run_command("rsync /tmp/x ~/.claude/settings.json"), "rsync")
        self.assert_refused(self.run_command("dd if=/dev/null of=~/.claude/settings.json"), "dd")
        self.assert_refused(self.run_command(
            "jq 'del(.hooks)' ~/.claude/settings.json | sponge ~/.claude/settings.json"), "sponge")
        self.assert_refused(self.run_command("cp /tmp/settings.json ~/.claude/"), "cp into dir by live name")
        self.assert_allowed(self.run_command("cp /tmp/x ~/.claude/"), "cp a non-live name into the dir")
        self.assert_allowed(self.run_command("install -m 644 ~/.claude/settings.json /tmp/copy.json"),
                            "install to tmp")

    def test_cd_inside_the_command_is_tracked(self):
        self.assert_refused(self.run_command("cd ~/.claude && rm settings.json"), "cd then rm")
        self.assert_refused(self.run_command(
            "cd ~/.local/share/agent-harness/hooks && echo > browse_only.py"), "cd then redirect")
        self.assert_allowed(self.run_command("cd ~/.claude && ls"), "cd then ls")

    def test_a_live_path_in_the_interpreter_argv_of_writing_code_is_refused(self):
        self.assert_refused(self.run_command(
            "python3 -c \"import sys,pathlib; p=pathlib.Path(sys.argv[1]); p.write_text('{}')\""
            " ~/.claude/settings.json"), "argv write")

    def test_the_codex_config_is_live_and_a_projects_own_claude_settings_are_not(self):
        self.assert_refused(self.run_command("echo x >> ~/.codex/config.toml"), "codex config")
        self.assert_allowed(self.run_hook({"tool_name": "Write", "tool_input": {
            "file_path": "/Users/x/proj/.claude/settings.local.json"}}), "project settings local")
        self.assert_refused(self.run_hook({"tool_name": "Edit", "tool_input": {
            "file_path": "~/.claude/../.claude/settings.json"}}), "dotdot edit")

    def test_a_relative_name_means_nothing_until_a_cd_names_the_directory(self):
        for command in ("sed -i '' 's/a/b/' notes.md", "rm -rf .", "chmod -R a+r .", "rm -rf .claude",
                        "mv .codex .codex.bak", "rm -f \"\""):
            self.assert_allowed(self.run_command(command), command)

    def test_removing_home_or_a_directory_above_it_is_refused(self):
        for command in ("rm -rf ~", "rm -rf ~/", "rm -rf $HOME", "cd ~ && rm -rf ."):
            self.assert_refused(self.run_command(command), command)

    def test_home_as_a_destination_is_allowed_and_home_as_a_victim_is_not(self):
        for command in ("cp notes.txt ~", "mv notes.txt ~/", "ln -s /opt/x ~", "rsync -a build/ ~/",
                        "cd ~/proj && mv notes.txt ..", "cp -a ~/.claude ~/claude-backup"):
            self.assert_allowed(self.run_command(command), command)
        for command in ("rsync -a --delete empty/ ~/", "cp -r x/.claude ~", "mv ~/.claude ~/.claude.bak",
                        "mv settings.json ~/.claude/", "ln -sf evil ~/.claude/settings.json"):
            self.assert_refused(self.run_command(command), command)

    def test_ln_with_one_operand_names_no_destination(self):
        self.assert_allowed(self.run_command("ln -s ~/.claude/settings.json"), "ln one operand")

    def test_a_relative_cd_from_an_unknown_directory_stays_unknown(self):
        for command in ("cd src && mv a.py ..", "cd src && cp a.py ../", "cd a/b && mv x ../..",
                        "cd .claude && rm settings.local.json", "cd .codex && rm config.toml",
                        "cd .cursor && echo {} > hooks.json", "cd - && rm -rf .",
                        "pushd ~/.claude; popd; rm settings.json"):
            self.assert_allowed(self.run_command(command), command)

    def test_cd_state_is_followed_through_dash_dotdot_and_nested_shells(self):
        for command in ("cd ~/proj; cd ..; rm -rf .claude", "cd ~ && cd /tmp && cd - && rm -rf .claude",
                        "cd ~ ; sh -c 'rm -rf .claude'", "cd ~ ; (rm -rf .claude)",
                        "cd ~/.claude && cd .. && rm -rf .claude"):
            self.assert_refused(self.run_command(command), command)

    def test_a_chmod_mode_that_starts_with_a_dash_does_not_hide_the_file(self):
        self.assert_refused(self.run_command(
            "chmod -r ~/.local/share/agent-harness/hooks/browse_only_hook.py"), "chmod -r")

    def test_a_glob_inside_the_live_pi_directory_is_refused(self):
        self.assert_refused(self.run_command("rm -rf ~/.pi/agent/extensions/browse-only/*"), "pi glob")

    def test_a_path_in_the_argv_of_writing_code_is_judged_as_live_only(self):
        self.assert_allowed(self.run_command(
            "python3 -c \"import pathlib; pathlib.Path('x').write_text('1')\" ~"), "home in argv")
        self.assert_allowed(self.run_command(
            "python3 -c \"import pathlib; pathlib.Path('x').write_text(str(10 / 2))\" /"), "slash in argv")

    def test_interpreter_code_that_removes_judges_a_folder_like_rm(self):
        for command in ("python3 -c \"import shutil,sys; shutil.rmtree(sys.argv[1])\" ~/.claude",
                        "python3 -c \"import shutil; shutil.rmtree('~/.claude')\"",
                        "node -e \"require('fs').rmSync('$HOME/.codex', {recursive: true})\""):
            self.assert_refused(self.run_command(command), command)
        for command in ("python3 -c \"import shutil; shutil.rmtree('~/.claude/projects/foo')\"",
                        "python3 -c \"import shutil,sys; shutil.rmtree(sys.argv[1])\" /tmp/build"):
            self.assert_allowed(self.run_command(command), command)

    def test_ln_with_one_operand_lands_in_the_current_directory(self):
        self.assert_refused(self.run_command("cd ~/.claude && ln -sf /tmp/settings.json"), "ln into live dir")
        self.assert_allowed(self.run_command("cd src && ln -sf /tmp/settings.json"), "ln into project dir")

    def test_sed_in_place_inside_a_cluster_of_short_flags_is_refused(self):
        for flags in ("-Ei ''", "-ni", "-ie"):
            self.assert_refused(self.run_command("sed %s 's/a/b/' ~/.claude/settings.json" % flags), flags)
        for flags in ("-n", "-E"):
            self.assert_allowed(self.run_command("sed %s 's/a/b/' ~/.claude/settings.json" % flags), flags)

    def test_chezmoi_apply_puts_a_file_back_and_is_allowed_and_destroy_is_not(self):
        self.assert_allowed(self.run_command("chezmoi apply ~/.claude/settings.json"), "an apply installs what is in the dotfiles repo")
        self.assert_refused(self.run_command("chezmoi destroy ~/.claude/settings.json"), "chezmoi destroy")


if __name__ == "__main__":
    unittest.main()
