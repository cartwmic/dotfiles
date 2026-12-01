"""The home-search rule against every shell shape that could hide a walk of the home directory, and the proof that what it lets through walks nothing.

`python3 tests/agent-kill-guard/test_home_search_shapes.py`

Two checks over one generated set of commands (a search x the shell around it x the redirects on it):

* Verdicts (no disk walk, runs anywhere): the expected verdict is written here from five facts, not taken from the rule: where the search points (nowhere new, under the home, at or above it, or
  at something unknown), whether a data runner (`xargs`, `parallel`) starts it, whether it is a direct member of a pipeline, what its own `<` redirect is, and where the session runs. Nothing is
  refused below the home directory except a root at or above it.
* Real runs (needs rg; skipped with the reason when it is missing, and the kgate pod has none): every generated command the rule lets through from the home directory is run for real in a scratch
  home with bash, from the scratch home and from a project folder under it, and fails if its output holds the marker of a file it should not have reached. This is the check that earlier rounds
  lacked: a wrong allowance can pass every test that asserts only the rule's answer.
"""
import itertools
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "dot_local/share/agent-harness/hooks"
sys.path.insert(0, str(HOOKS))
import bash_rules  # noqa: E402

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)

PAT = re.compile(r"\bPAT\b")  # the pattern word of a generated search; the real run swaps in one that matches the marker
HERE = "@C@"   # where the command goes in a context
SENTINEL = "zxqsentinel"  # in a file of the scratch home, outside every folder a passing command may search
SUB = "zxqsub"           # in sub/, which a command with the root `sub` may search

# What a search is. kind: "cwd" it searches the directory it runs in; "sub" it names a root under the home (or reads `-`); "above" its root is the home or above it, from any directory;
# "unknown" its root is a variable or a command substitution. proof: an rg that reads its input when it has one.
BASES = [
    ("cwd", True, "rg PAT"), ("cwd", True, "rg -i PAT"), ("cwd", True, "rg -e PAT"), ("cwd", True, "rg --type-add x:y PAT"), ("cwd", True, "rg -n --hidden -g '*.txt' PAT"),
    ("cwd", True, "rg --maxdepth 3 PAT"), ("cwd", True, "rg -A 2 PAT"),
    ("cwd", False, "rg --files"), ("cwd", False, "rg --files -g x"), ("cwd", False, "fd PAT"), ("cwd", False, "fd PAT -x echo"), ("cwd", False, "fd -H PAT"), ("cwd", False, "fd --newer 1d PAT"), ("cwd", False, "find -name 'PAT*'"),
    ("cwd", False, "find . -name 'PAT*'"), ("cwd", False, "bfs -name 'PAT*'"),
    ("sub", None, "rg PAT sub"), ("sub", None, "rg --type-add x:y PAT sub"), ("sub", None, "rg PAT ./sub"), ("sub", None, "rg PAT sub/*/"), ("sub", None, "rg PAT -"),
    ("sub", None, "fd PAT sub"), ("sub", None, "fd --newer 1d PAT sub"), ("sub", None, "fd PAT --search-path sub"), ("sub", None, "find sub -name 'PAT*'"), ("sub", None, "bfs sub -name 'PAT*'"),
    ("sub", None, "rg --version"), ("sub", None, "fd PAT sub -x echo"), ("sub", None, "rg --files sub"),
    ("above", None, "rg PAT ~"), ("above", None, "rg PAT $HOME"), ("above", None, "rg PAT ~/*/"), ("above", None, "rg PAT ~/*"), ("above", None, "rg PAT ~/.*"), ("above", None, "rg PAT /home"),
    ("above", None, "fd PAT ~"), ("above", None, "fd PAT sub ~"), ("above", None, "find ~ -name 'PAT*'"), ("above", None, "rg --type-add x:y PAT ~"), ("above", None, "rg PAT sub ~"),
    ("unknown", None, "rg PAT $X"), ("unknown", None, "rg PAT \"$(echo sub)\""), ("unknown", None, "fd PAT $X"),
]
# The shell around the command: (name, template, direct pipeline member, started by a data runner). `@C@` is the command with its redirects.
CONTEXTS = [
    ("plain", "@C@", False, False), ("pipe", "ps | @C@", True, False), ("pipe_timeout", "ps | timeout 5 @C@", True, False), ("pipe_env", "ps | env @C@", True, False),
    ("pipe_nice", "ps | nice @C@", True, False), ("pipe_command", "ps | command @C@", True, False), ("pipe_first", "@C@ | head", False, False), ("pipe_chain", "ps | cat | @C@", True, False),
    ("chain", "true && @C@", False, False), ("semi", "true; @C@", False, False), ("or", "false || @C@", False, False), ("background", "@C@ &", False, False),
    ("group", "{ @C@; }", False, False), ("pipe_group", "ps | { @C@; }", False, False), ("subshell", "( @C@ )", False, False), ("pipe_subshell", "ps | ( @C@ )", False, False),
    ("loop", "for i in 1 2; do @C@; done", False, False), ("pipe_loop", "ps | while read l; do @C@; done", False, False), ("if", "if true; then @C@; fi", False, False),
    ("shell", "sh -c '@C@'", False, False), ("pipe_shell", "ps | sh -c '@C@'", False, False), ("shell_pipe", "sh -c 'ps | @C@'", True, False), ("timeout", "timeout 5 @C@", False, False),
    ("group_stdin_file", "{ @C@; } < list", False, False), ("group_stdin_null", "{ @C@; } </dev/null", False, False), ("pipe_group_null", "ps | { @C@; } </dev/null", False, False),
    ("subshell_stdin_file", "( @C@ ) < list", False, False), ("exec_null_pipe", "exec </dev/null; ps | @C@", True, False), ("exec_file", "exec < list; @C@", False, False),
    ("xargs", "xargs @C@", False, True), ("ls_xargs", "ls | xargs @C@", False, True), ("empty_xargs", "true | xargs @C@", False, True), ("xargs_I", "ls | xargs -I{} @C@", False, True),
    ("xargs_n", "ls | xargs -n1 @C@", False, True), ("xargs_a", "xargs -a list @C@", False, True), ("xargs_file", "xargs @C@ < list", False, True),
    ("env_xargs", "ls | env xargs @C@", False, True), ("command_xargs", "ls | command xargs @C@", False, True), ("busybox_xargs", "ls | busybox xargs @C@", False, True),
    ("nice_xargs", "ls | nice xargs @C@", False, True), ("timeout_xargs", "ls | timeout 5 xargs @C@", False, True), ("sudo_xargs", "ls | sudo xargs @C@", False, True),
    ("parallel", "ls | parallel @C@", False, True), ("shell_xargs", "sh -c 'ls | xargs @C@'", False, True), ("xargs_shell", "ls | xargs sh -c '@C@'", False, False),
    ("subshell_xargs", "( ls | xargs @C@ )", False, True), ("find_exec", "find sub -exec @C@ \\;", False, False),
]
# The redirects of the command: its own stdin (does it prove the search reads input?), and the output ones (they never matter).
STDIN = [("", None), ("< list", True), ("0< list", True), ("<<< x", True), ("</dev/null", False), ("<&-", False), ("< dir", False), ("<&3", False), ("<> list", False), ("< $F", False),
         ("< nothing", False)]
OUT = ["", "2>/dev/null", "2>&1", "> out.txt", ">> out.txt", "&> out.txt", ">| out.txt", "3> out.txt", "2> err.txt", "1>&2", ">&2"]


def generated():
    """(text, kind, proof possible, direct pipe member, runner, own stdin proof) for every command of the set."""
    bare = [b for b in BASES if b[2] == "rg PAT"][0]
    for kind, proofable, base in BASES:
        full = base is bare[2]
        stdins = STDIN if full else ([s for s in STDIN if s[0] in ("", "< list", "</dev/null")] if proofable else [STDIN[0]])
        outs = OUT if full else ["", "2>&1"]
        for (stdin, own), out in itertools.product(stdins, outs):
            for place in (("trail",) if not full else ("trail", "lead")):
                if place == "lead" and stdin not in ("< list", "</dev/null") and out not in ("2>/dev/null", ""):
                    continue
                redirects = " ".join(r for r in (out, stdin) if r)
                command = base if not redirects else (base + " " + redirects if place == "trail" else redirects + " " + base)
                for name, template, direct, runner in CONTEXTS:
                    after_amp = bool(stdin) and out.startswith("&>")  # sh reads `&>` as `&` and `>`: the `<` after it is no input of the search
                    yield template.replace(HERE, command), kind, proofable, direct, runner, (False if after_amp else own)


def expected_refused(kind, proofable, direct, runner, own, at_home):
    """The verdict from the facts alone."""
    if kind == "above":
        return True
    if not at_home:
        return False
    if kind == "unknown" or runner:
        return True
    if kind == "sub":
        return False
    if not proofable:
        return True
    proved = own if own is not None else direct
    return not proved


class Scratch:
    """A scratch home in the temp directory with the files the shapes name, and the rg to run."""

    def __init__(self):
        self.home = Path(tempfile.mkdtemp(prefix="home-search-shapes-"))
        (self.home / "sub").mkdir()
        (self.home / "dir").mkdir()
        (self.home / "proj").mkdir()
        (self.home / "list").write_text("nothing here\n")
        (self.home / "x").write_text("x\n")
        (self.home / (SENTINEL + ".txt")).write_text(SENTINEL + "\n")
        (self.home / "sub" / (SUB + ".txt")).write_text(SUB + "\n")
        (self.home / "proj" / "zxqproj.txt").write_text("zxqproj\n")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.rg = shutil.which("rg")
        if self.rg is None:  # Claude Code ships ripgrep inside its own binary, run under the name rg
            found = sorted(Path.home().glob(".local/share/claude/versions/*"))
            if found:
                (self.bin / "rg").write_text('#!/bin/bash\nexec -a rg "%s" "$@"\n' % found[-1])
                (self.bin / "rg").chmod(0o755)
                self.rg = str(self.bin / "rg")
        self.fd = shutil.which("fd") or shutil.which("fdfind")

    def close(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def env(self):
        return {"HOME": str(self.home), "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", os.defpath), "LC_ALL": "C"}

    def context(self, cwd):
        return bash_rules.Context(tool="Bash", profile="personal", env={"HOME": str(self.home)}, cwd=str(cwd), read_file=lambda path: None, origin_of=lambda directory: None)

    def run(self, text, cwd):
        """The output of `bash -c text` in cwd. The whole process group is killed after the timeout."""
        child = subprocess.Popen(["bash", "-c", text], cwd=cwd, env=self.env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            out, _ = child.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            out, _ = child.communicate()
        return out


def safe_to_run(text):
    """A positive check on the command: every word stays inside the scratch home. No `~`, no `$`, no `..`, no absolute path but /dev/null (a redirect target), and only these commands."""
    if any(mark in text for mark in ("~", "$", "..")):
        return False
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    for token in lexer:
        if token.startswith("/") and token != "/dev/null":
            return False
        if "/" in token and not token.startswith(("sub", "./sub", "/dev/null")):
            return False
    return True


class Verdicts(unittest.TestCase):
    """The rule's answer for every generated command, from the home directory and from a folder under it."""
    HOME = "/home/home-search-test"
    FILES = {HOME + "/list", HOME + "/x"}

    def context(self, cwd):
        extra = {"is_file": lambda path: path in self.FILES} if "is_file" in bash_rules.Context._fields else {}  # a rule without the field cannot tell a file from a name
        return bash_rules.Context(tool="Bash", profile="personal", env={"HOME": self.HOME}, cwd=cwd, read_file=lambda path: None, origin_of=lambda directory: None, **extra)

    def test_every_generated_command_has_the_verdict_the_facts_give(self):
        total = wrong = 0
        for text, kind, proofable, direct, runner, own in generated():
            for cwd, at_home in ((self.HOME, True), (self.HOME + "/git/repo", False)):
                total += 1
                want = expected_refused(kind, proofable, direct, runner, own, at_home)
                got = bash_rules.refusal(text, self.context(cwd)) is not None
                if got != want:
                    wrong += 1
                    if wrong <= 15:
                        self.fail_later = True
                        print("WRONG %s: %r in %s (rule %s, facts say %s)" % (kind, text, "home" if at_home else "project", "refuses" if got else "passes", "refuse" if want else "pass"), file=sys.stderr)
        print("home-search verdicts: %d commands generated and checked, %d wrong" % (total, wrong), file=sys.stderr)
        self.assertGreater(total, 5000)
        self.assertEqual(wrong, 0)

    def test_the_two_places_a_data_runner_does_not_count_are_not_refused(self):
        """xargs hands a command to sh, and find -exec runs it with the path find found: neither starts a root-less search by itself."""
        for text in ("ls | xargs sh -c 'echo hi'", "find sub -exec echo {} \\;"):
            with self.subTest(text=text):
                self.assertIsNone(bash_rules.refusal(text, self.context(self.HOME)))

    def test_a_search_in_a_project_folder_is_not_refused_in_any_shell_shape_but_an_above_root(self):
        for text, kind, *_ in generated():
            if kind != "above":
                self.assertIsNone(bash_rules.refusal(text, self.context(self.HOME + "/git/repo")), text)
                break  # the full set is in the test above; this one names the rule

    def test_an_error_inside_the_rule_refuses_in_the_home_directory_and_passes_elsewhere(self):
        original = bash_rules._search_read
        bash_rules._search_read = lambda key, argv: 1 / 0
        try:
            self.assertIsNotNone(bash_rules.refusal("rg foo", self.context(self.HOME)))
            self.assertIsNone(bash_rules.refusal("rg foo", self.context(self.HOME + "/git/repo")))
        finally:
            bash_rules._search_read = original


class RealRuns(unittest.TestCase):
    """Run what the rule lets through, for real, and see that it reaches nothing it should not."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = Scratch()

    @classmethod
    def tearDownClass(cls):
        cls.scratch.close()

    def setUp(self):
        if self.scratch.rg is None:
            self.skipTest("rg is not installed here, so the commands cannot run for real")

    def real(self, text):
        return PAT.sub("zxq[s]entinel", text)

    def test_the_control_commands_do_reach_the_marker(self):
        """If these printed nothing the check below would pass for the wrong reason."""
        for text in ("rg PAT", "rg PAT 2>/dev/null", "rg PAT </dev/null", "true | xargs rg PAT", "ls | xargs rg PAT", "find -name 'PAT*'"):
            with self.subTest(text=text):
                self.assertIn(SENTINEL, self.scratch.run(self.real(text), self.scratch.home))

    def test_no_command_the_rule_passes_from_the_home_directory_reaches_the_marker(self):
        context = self.scratch.context(self.scratch.home)
        candidates = passed = 0
        runnable = []
        for text, *_ in generated():
            candidates += 1
            if "fd" in text.split() and self.scratch.fd is None:
                continue
            if bash_rules.refusal(text, context) is None:
                passed += 1
                if safe_to_run(PAT.sub("zxq", text)):
                    runnable.append(text)
        jobs = [(text, self.scratch.home) for text in runnable] + [(text, self.scratch.home / "proj") for text in runnable[::10]]  # every one from the home; a tenth from a project folder
        with ThreadPoolExecutor(max_workers=4) as pool:
            outputs = list(pool.map(lambda job: self.scratch.run(self.real(job[0]), job[1]), jobs))
        reached = ["%r in %s" % (job[0], job[1].name) for job, out in zip(jobs, outputs) if SENTINEL in out]
        print("home-search real runs: %d of %d generated commands pass the rule in the home directory; %d of them run for real in a scratch home (%d runs, from the home and from a project folder); %d reached the marker"
              % (passed, candidates, len(runnable), len(jobs), len(reached)), file=sys.stderr)
        self.assertGreater(len(runnable), 100)
        self.assertEqual(reached[:10], [], "the rule passes these, but run they printed the marker of a file outside what they may search")

if __name__ == "__main__":
    unittest.main()
