"""bash_rules.py is a template: the personal profile's render leaves out the dead bash-engine rule (a hand-typed `loop-engine` write) and the retired door rule, every other profile's render keeps them.

The work profile's render must stay byte-identical to the file before it became a template (the pull request that made it one shows the comparison).
    python3 tests/agent-kill-guard/test_personal_render.py
"""
import ast
import importlib.util
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import hooks_render  # noqa: E402

DEAD = re.compile(r"bash_engine_rule|BASH_ENGINE|bash-engine|ENGINE_OVERRIDE|ENGINE_WRITES|ENGINE_FIX|ENGINE_NOT_BUILT|_engine_write|loop-engine|door_rule|playbook rule at")


def _load_personal_bash_rules():
    """bash_rules.py as the personal profile renders it, under its own module name, so the work module other tests import as `bash_rules` is left alone."""
    hooks = hooks_render.hooks_dir("personal")
    sys.path.insert(0, str(hooks))  # its sibling imports (refuse_pattern_kill, gh_surface) resolve from the same folder
    try:
        spec = importlib.util.spec_from_file_location("bash_rules_personal", hooks / "bash_rules.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["bash_rules_personal"] = module
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(hooks))
    return module


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class PersonalRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.personal = hooks_render.render("personal")
        cls.work = hooks_render.render("axon-work-computer")

    def test_the_personal_render_has_none_of_the_dead_rule(self):
        self.assertIsNone(DEAD.search(self.personal), DEAD.search(self.personal))

    def test_the_work_profiles_keep_it(self):
        for profile in ("axon-work-computer", "work", "termux"):
            with self.subTest(profile=profile):
                text = hooks_render.render(profile)
                self.assertIn("def bash_engine_rule", text)
                self.assertRegex(text, r"credential_rule, home_search_rule, bash_engine_rule, apply_rule")
        self.assertEqual(hooks_render.render("work"), self.work)

    def test_the_personal_render_compiles_and_keeps_every_other_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bash_rules.py"
            path.write_text(self.personal)
            py_compile.compile(str(path), cfile=str(Path(tmp) / "x.pyc"), doraise=True)
        rules = re.search(r"^RULES = \((.*)\)$", self.personal, re.M).group(1)
        self.assertEqual(rules.replace("shartifact_switch_rule, ", ""), re.search(r"^RULES = \((.*)\)$", self.work, re.M).group(1).replace("bash_engine_rule, ", "").replace(", door_rule", ""))

    # The lines the personal render rewords (the template guards on them): personal text -> the work line it has. The work render keeps each work line exactly.
    REWORDED = {
        "              form lacks). The playbook CLI runs gh as a child process the hook never sees, so it passes.":
            "              form lacks). The playbook CLI and loop_engine_bump.py run gh as a child process",
        "    + MERGE_BARE_PLAYBOOK":
            "    + MERGE_BARE_PINS + MERGE_BARE_PLAYBOOK",
        '        for old, new in ((MERGE_BARE_COORDINATOR, "Run "), ("; " + MERGE_BARE_ADMIN + MERGE_BARE_PLAYBOOK, ".")):':
            '        for old, new in ((MERGE_BARE_COORDINATOR, "Run "), (MERGE_BARE_ADMIN, ""), (MERGE_BARE_PINS + MERGE_BARE_PLAYBOOK, "pin bumps use loop_engine_bump.py.")):',
        "  issue-body  (personal: everywhere)  `gh issue create` (`gh issue new`, a `-R` before the verb) and a `gh api` POST on `repos/<o>/<r>/issues` (or the graphql `createIssue`): use":
            "  issue-body  (work only: the personal profile reads no coordinator checkout)  `gh issue create` (`gh issue new`, a `-R` before the verb) and a `gh api` POST on `repos/<o>/<r>/issues` (or the graphql `createIssue`): use",
        '    """True on every personal machine: the coordinator repository is retired there."""':
            '    """True when this machine runs no coordinator: personal desktop outside the agent host pod."""',
        '    return ctx.profile == "personal"':
            '    return ctx.profile == "personal" and not ctx.container',
        '        if repo and COORDINATOR.search(repo) and not _coordinator_off(ctx):  # no personal machine has a coordinator merge script':
            '        if repo and COORDINATOR.search(repo) and not _coordinator_off(ctx):  # the personal desktop has no coordinator merge script (the pod still runs the coordinator)',
        '    if _coordinator_off(ctx):  # no personal machine has a coordinator daemon checkout to protect':
            '    if _coordinator_off(ctx):  # the personal desktop has no coordinator daemon checkout to protect; the pod still does',
        "              a table in a Proven section, a Decisions: line, ask/decision/grant or job ids; it belongs in the PR's agent record, playbook 5a05bfe8; a":
            "              a table in a Proven section, a Decisions: line, ledger or job ids; it belongs in the PR's agent record, playbook 5a05bfe8; a",
        "              names kgate and a throwaway namespace on the homelab cluster. Read-only commands (`docker ps`, `images`,":
            "              names kgate and a throwaway namespace on the homelab cluster (ledger grant 21). Read-only commands (`docker ps`, `images`,",
        '    "Run the job on kgate (`run-and-wake -- kgate -- <cmd>`), or in a throwaway namespace on the homelab cluster "':
            '    "Run the job on kgate (`run-and-wake -- kgate -- <cmd>`), or in a throwaway namespace on the homelab cluster under ledger grant 21 "',
        'ONE_TEST = "To run a test, type `kgate test <file> [Class.test_m]` or `kgate test <folder>`: one named test runs here for up to a minute, the rest on the cluster (for a long run: `run-and-wake -- kgate test <folder>`)."':
            'ONE_TEST = "One Python test while editing is fine here: `python3 tests/<folder>/test_x.py Class.test_m` (the file run directly), `python3 -m unittest pkg.module.Class.test_name`, `pytest path.py::test_x` or `pytest -k expr`."',
        '        message = Matched(_comment_refusal(gh, repo or "OWNER/REPO"), "gh " + command)':
            '        message = Matched(PUBLIC_COMMENT % (gh.group, gh.verb, repo or "OWNER/REPO", gh.group, gh.verb), "gh " + command)',
        "              `issue-open --title T --body-file F`, which checks the title and the body for private details, then runs":
            "              `issue-open --title T --body-file F`, which expands the `{{claim:ID}}` tokens in F (`claims ran --expect-exit N -- <cmd>`, `claims read`, `claims said` and `claims none` print them), adds the Sources footer, then runs",
        "              `gh issue create` as a child process the hook never sees. `gh issue comment|close|view|list` pass, and `gh issue edit` with text is refused (dotfiles issue 890).":
            "              `gh issue create` as a child process the hook never sees. `gh issue comment|close|view|list` pass, and `gh issue edit` with text is refused (dotfiles issue 890). The rule refuses only where `src/claims/cli.ts` exists in",
        '    "`gh issue create` is refused in agent sessions: nothing checks an issue title or body typed by hand for private details before it is public. "':
            '    "`gh issue create` is refused in agent sessions: an issue body typed by hand states facts (a count, a state, a line of code) with no source, and nothing checks them before a person reads it. "',
        '    "Use `issue-open --title T --body-file F [--repo OWNER/REPO] [--label L ...]` (F is the body file, `-` reads it from stdin). It checks both, posts the body as written and prints the issue\'s URL. "':
            '    "Use `issue-open --title T --body-file F [--repo OWNER/REPO] [--label L ...]` (F is the body file, `-` reads it from stdin). Put each fact in the body as the token a tool printed: "',
        '    "`issue-open --dry-run ...` shows the body and creates nothing. "':
            '    "`claims ran --expect-exit N -- <cmd>` (N is the exit the command must give: 0 for a pass, 1 for a control that must fail) or `claims read <repo>:<path>:<a>-<b>` print `{{claim:ID}}`; where nothing can be observed, `claims said <text>` or `claims none <reason>` print one that shows as unsourced. "',
        '         "read", "kill", "brew", "apt", "apt-get", "dnf", "pacman", "pip", "pip3", "ledger", "pr-open", "pr-body-check", "public-text-check"}  # programs whose arguments are text, not a command to run: a searcher\'s name among them is not a search':
            '         "read", "kill", "brew", "apt", "apt-get", "dnf", "pacman", "pip", "pip3", "claims", "ledger", "pr-open", "pr-body-check", "public-text-check"}  # programs whose arguments are text, not a command to run: a searcher\'s name among them is not a search',
        '    """ISSUE_OPEN, from gh_surface\'s verdict: an issue made by `gh issue create`, a REST POST on `issues` or the graphql `createIssue` has to go through `issue-open`, which':
            '    """ISSUE_OPEN, from gh_surface\'s verdict: an issue made by `gh issue create`, a REST POST on `issues` or the graphql `createIssue` has to go through `issue-open`. It waits until',
        '    checks the title and the body for private details."""':
            '    the coordinator checkout holds the claims command; the refusals of the table (an issue\'s text, `gh issue delete`) do not wait, since they name no tool to install."""',
        '    "Run the job with `run-and-wake -- <cmd>` and end your turn: the end of the job wakes you."':
            '    "Run the job with `run-and-wake -- <cmd>`: builders wait for it as run-and-wake says, and other seats end their turn."',
        '    if ctx.profile not in GATE_PROFILES:':
            '    if ctx.profile not in GATE_PROFILES or not _issue_open_armed(ctx):',
        '        repo = (link.group(1) if link else None) or _merge_repo(gh, cmd, ctx)  # a URL names the repository gh posts to, then --repo, then GH_REPO, then the checkout':
            '        repo = (link.group(1) if link else None) or gh.argv.value("repo") or _repo_of((ctx.origin_of or origin_of)(cmd.cwd or ctx.cwd))  # a URL names the repository gh posts to, whatever the checkout is',
    }

    def test_every_line_of_the_personal_render_is_in_the_work_render(self):
        """The personal render only leaves lines out (the dead rule, its header entry, its flag row, its name in RULES and the count in the first line), and rewords the REWORDED lines."""
        work = set(self.work.splitlines())
        personal = set(self.personal.splitlines())
        for personal_line, work_line in self.REWORDED.items():
            self.assertIn(personal_line, personal)
            self.assertIn(work_line, work)
        lines = [self.REWORDED.get(l, l) for l in self.strip_switch(self.personal).splitlines()]
        self.assertEqual([l for l in lines if l not in work and not l.startswith(("RULES = (", '"""Seventeen refusals'))], [])

    @staticmethod
    def strip_switch(text):
        """The things the personal render adds: the shartifact-switch rule (the Bash side of the vouch kill-switch guard), its two header lines and its place in RULES,
        the wording that names the agent-written header, and the check of the note of a close or reopening (its flag rows, its lines in public_comment_rule,
        and the two lines of _and_listed that drop a relative file after a change of folder)."""
        text = re.sub(r"# --- agent-header: personal only \(begin\) ---.*?# --- agent-header: personal only \(end\) ---\n", "", text, flags=re.S)
        text = re.sub(r"# --- shartifact-switch: personal only \(begin\) ---.*?# --- shartifact-switch: personal only \(end\) ---\n", "", text, flags=re.S)
        text = re.sub(r"  shartifact-switch \(personal only\).*\n.*\n", "", text)
        text = re.sub(r'    \("(?:pr|issue)", "(?:close|reopen)"\): .*\n', "", text)
        text = re.sub(r"        if \(gh.group, gh.verb\) in NOTE_VERBS:\n            body_file, inline = _note\(walk, cmd, gh\)\n", "", text).replace("COMMENT_VERBS + NOTE_VERBS", "COMMENT_VERBS")
        text = re.sub(r'            if _base\(.*\) in \("cd", "pushd", "popd"\):  # the same relative path.*\n                passed = .*\n', "", text)
        return text.replace("shartifact_switch_rule, ", "")

    def test_the_personal_render_adds_only_the_shartifact_switch_rule(self):
        self.assertIn("def shartifact_switch_rule", self.personal)
        self.assertNotIn("shartifact_switch_rule", self.work)
        self.assertNotIn("disable-shartifact-vouch", self.work, "the work render names nothing of the personal kill switch")

    def test_the_merge_refusal_ends_at_its_last_rule_with_no_hint_for_the_retired_bump(self):
        bash_rules = _load_personal_bash_rules()
        said = bash_rules._merge_bare(bash_rules.Context(tool="Bash", profile="personal", env={"HOME": "/nonexistent"}, cwd="/work", read_file=lambda path: None,
                                                         origin_of=lambda directory: None, platform="linux"))
        self.assertTrue(said.endswith("and a description with no Proven section)."), said[-200:])
        self.assertNotIn("loop_engine_bump", self.personal)

    def test_the_note_of_a_close_or_reopening_is_read_with_the_gh_wrappers_rows_and_on_personal_only(self):
        wrapper = ast.literal_eval(re.search(r"^FLAGS = (\{.*?^\})", (hooks_render.REPO / "scripts/gh-wrapper").read_text(), re.M | re.S).group(1))
        bash_rules = _load_personal_bash_rules()
        self.assertEqual(len(bash_rules.NOTE_VERBS), 4)
        for key in bash_rules.NOTE_VERBS:
            self.assertEqual(bash_rules.FLAG_ROWS[key], wrapper[key])
        self.assertNotIn("NOTE_VERBS", self.work)

    def test_the_comment_refusals_name_a_way_the_gh_wrapper_lets_through(self):
        bash_rules = _load_personal_bash_rules()

        def refusal(text):
            ctx = bash_rules.Context(tool="Bash", profile="personal", env={"HOME": "/nonexistent"}, cwd="/work", read_file=lambda path: None, origin_of=lambda directory: None,
                                     platform="linux", visibility=lambda repo: "public")
            return str(bash_rules.refusal(text, ctx)[1])
        reply = refusal("gh pr comment 5 -R o/r --body hello")
        self.assertIn("`pr-thread-reply --repo o/r --pr N --body-file F`", reply)
        self.assertNotIn("gh pr comment ...", reply)      # no raw gh command to copy
        for text in ("gh issue comment 5 -R o/r --body hello", "gh pr comment 5 -R o/r --edit-last --body hello", "gh pr review 5 -R o/r --comment --body hello"):
            with self.subTest(text):
                said = refusal(text)
                self.assertIn("public-text-check --repo o/r --file comment=F", said)
                self.assertIn("the line `> [!NOTE]`, the line `> \U0001f916 Agent-assisted reply for @LOGIN`", said)
        for word in ("pr-thread-reply", "AGENT_HEADER", "Agent-assisted"):
            self.assertNotIn(word, self.work)

    def test_no_personal_refusal_mentions_ledger(self):
        """Every refusal the personal render can give, and its module docstring, is free of the retired word "ledger". Each case must be refused by the rule it names, and together they reach every rule the personal render runs."""
        bash_rules = _load_personal_bash_rules()
        with tempfile.TemporaryDirectory() as home:
            live = os.path.join(home, "git", "coordinator")

            def ctx(cwd="/work", raw=False, **kw):
                return bash_rules.Context(tool="Bash", profile="personal", env={"HOME": home, "LAND_RAW_MERGE": "1" if raw else "0"}, cwd=cwd, read_file=lambda path: None,
                                          origin_of=lambda directory: None, platform="linux", **kw)

            cases = [
                ("poll", "until test -f /tmp/done; do sleep 2; done", {}),
                ("heredoc", "cat > /tmp/x.md <<EOF\nnow `date`\nEOF", {}),
                ("kube", "kubectl --context example-context get pods", {}),
                ("rollout", "kubectl rollout restart deployment/agent-host -n agent-host", {}),
                ("merge", "gh pr merge 5 --squash", {}),
                ("raw_merge", "gh pr merge 5 --squash", {"raw": True}),
                ("merge", "ci-main-status --merge-gate cartwmic/dotfiles && pr-body-check cartwmic/dotfiles 5 && gh pr merge 6 --match-head-commit abc1234", {}),
                ("merge", "ci-main-status --merge-gate cartwmic/dotfiles --pr 4 && pr-body-check cartwmic/dotfiles 6 && gh pr merge 6 --match-head-commit abc1234", {}),
                ("merge", "gh pr merge 5 -R cartwmic/cartwmic-homelab-v2", {}),
                ("pr_body", "gh pr create --title T --body x", {}),
                ("pr_body", "gh pr edit 5 --body x", {}),
                ("pr_body", "gh api -X PATCH repos/cartwmic/dotfiles/pulls/5 -f body=x", {}),
                ("pr_body", "gh api -X PATCH repos/cartwmic/dotfiles/issues/5 -f body=x", {}),
                ("pr_body", "gh api -X PATCH repos/cartwmic/dotfiles/pulls/5 -f title=x", {}),
                ("pr_body", "gh api -X PATCH repos/cartwmic/dotfiles/issues/5 -f title=x", {}),
                ("pr_body", "pr-body-check --body-file /tmp/pr-body.md --title T && gh pr create --title T --body-file /tmp/pr-body.md", {}),
                ("issue_body", "gh issue create --title x --body y", {}),
                ("status_write", "gh api -X POST repos/cartwmic/dotfiles/statuses/abc1234 -f state=success -f context=merge-gate/passed", {}),
                ("public_comment", "gh pr comment 5 -R cartwmic/dotfiles --body hello", {"visibility": lambda repo: "public"}),
                ("docker", "docker run --rm alpine true", {}),
                ("heavy", "npm test", {"container": True}),
                ("heavy", "npm test", {"container": False}),
                ("stash", "git stash push -m x", {}),
                ("home_search", "find ~ -name x", {}),
                ("credential", "cat ~/.netrc", {}),
                ("credential", "sed 's/password=.*/password=<hidden>/' notes.txt", {}),
                ("shartifact_switch", "touch ~/.config/agent-harness/disable-shartifact-vouch", {}),
                ("apply", "chezmoi apply", {}),
            ]
            refused_by = set()
            for rule, text, kw in cases:
                with self.subTest(rule=rule, text=text):
                    found = bash_rules.refusal(text, ctx(**kw))
                    self.assertIsNotNone(found, "no rule refused it")
                    name, message, _ = found
                    self.assertEqual(name, rule)
                    refused_by.add(name)
                    self.assertNotIn("ledger", str(message).lower())
                    self.assertNotIn("`claims ", str(message))  # not installed on personal (tests/profiles/test_retired_commands.py)

            # live_git guards a coordinator checkout, and no personal machine has one, the pod included.
            for text, kw in (("git reset --hard origin/main", {"cwd": live}),
                             ("git reset --hard origin/main", {"cwd": live, "container": True, "coordinator_repo": live})):
                with self.subTest(text=text, **kw):
                    self.assertIsNone(bash_rules.refusal(text, ctx(**kw)))

            active = [rule for rule in bash_rules.RULES if rule not in (bash_rules.shartifacts_link_rule, bash_rules.live_git_rule)]
            self.assertEqual(len(active), 17)
            self.assertEqual(refused_by, {rule.__name__.replace("_rule", "") for rule in active})
            self.assertNotIn("ledger", (bash_rules.__doc__ or "").lower())


    # Test files of the rules that are on every profile. Run on the personal render they fail when any of those rules, or a constant they read, is gone from it.
    SHARED_RULE_TESTS = ["tests/agent-kill-guard/test_bash_rules.py", "tests/agent-kill-guard/test_dotfiles_apply_rule.py", "tests/agent-kill-guard/test_gh_surface.py",
                         "tests/agent-kill-guard/test_merge_gate_pr_binding.py", "tests/antigravity/test_guard.py", "tests/cursor/test_shell_guard.py"]

    def test_every_other_rule_still_passes_its_own_tests_on_the_personal_render(self):
        root = Path(__file__).resolve().parents[2]
        for test in self.SHARED_RULE_TESTS:
            with self.subTest(test=test):
                run = subprocess.run([sys.executable, str(root / test)], capture_output=True, text=True, cwd=root, timeout=300,
                                     env={**os.environ, "HOOKS_RENDER_PROFILE": "personal"})
                self.assertEqual(run.returncode, 0, run.stderr[-1500:])


if __name__ == "__main__":
    unittest.main()
