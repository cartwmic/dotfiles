"""The check of public text in T3's own pull request and issue tools (hooks/t3_text_gate.py), before a call leaves this machine.

Each case sends one harness's own hook payload to the hook command that harness's installer renders, in a scratch HOME laid out as deployed, with the real
`public-text-check` and class table. Only `gh` is a stand-in. The keys are made up and put together here, so no scanner sees one in the repository.

    python3 tests/t3-text-gate/test_t3_text_gate.py
"""
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import public_text_table  # noqa: E402
import source_slice  # noqa: E402

HOOKS = ROOT / "dot_local/share/agent-harness/hooks"
KEY = "ghp_" + "aB3" * 12
CLEAN = "Say what the change does."
TOOL_FIELDS = {  # the tool, a call that fills every field that carries text, the names of those fields
    "pull_request_create": ({"title": CLEAN, "body": CLEAN}, ["title", "body"]),
    "pull_request_update": ({"number": 5, "title": CLEAN, "body": CLEAN}, ["title", "body"]),
    "pull_request_respond": ({"number": 5, "body": CLEAN}, ["body"]),
    "pull_request_review": ({"verdict": "comment", "body": CLEAN, "comments": [{"path": "a", "line": 1, "body": CLEAN}, {"path": "b", "line": 2, "body": CLEAN}]},
                            ["body", "comments[0].body", "comments[1].body"]),
    "create_issue": ({"title": CLEAN, "body": CLEAN}, ["title", "body"]),
    "comment_on_issue": ({"key": "#5", "body": CLEAN}, ["body"]),
}
NO_TEXT = [("pull_request_update", {"number": 5, "ready": True, "addLabels": ["bug"]}), ("pull_request_respond", {"reviewThreadId": "t", "resolved": True}),
           ("pull_request_review", {"verdict": "approve", "expectedHeadSha": "abc", "comments": []})]
# A stand-in for GitHub: repos/acme/private is private, repos/acme/public is public, anything else is not found. It writes down what it was asked.
FAKE_GH = """#!/bin/sh
echo "$2" >> "$HOME/gh-asked"
case $2 in repos/acme/private) echo true;; repos/acme/public) echo false;; *) exit 1;; esac
"""


def shell_names(harness, tool, args):
    """The ways HARNESS names a T3 tool call, as (tool_name, tool_input)."""
    if harness == "cursor":
        dynamic = {"namespace": "t3-code", "toolName": tool}
        return [("MCP:" + tool, args), ("CallDynamicTool", {**dynamic, "arguments": args}), ("CallDynamicTool", {**dynamic, "arguments": json.dumps(args)})]
    return [("mcp__%s__%s" % ("t3_code" if harness == "codex" else "t3-code", tool), args)]


def with_text(args, field, text):
    """A copy of ARGS with the text field named like `comments[1].body` set to TEXT."""
    args = json.loads(json.dumps(args))
    index = re.fullmatch(r"comments\[(\d+)\]\.body", field)
    if index:
        args["comments"][int(index.group(1))]["body"] = text
    else:
        args[field] = text
    return args


def installed(harness):
    """[(matcher, command, timeout)] of the gate, as the harness's personal installer writes it into an empty file."""
    source = {"claude": "dot_claude/modify_settings.json.tmpl", "codex": "dot_codex/modify_hooks.json.tmpl", "cursor": "dot_cursor/modify_hooks.json.tmpl"}[harness]
    doc = json.loads(install(source, "{}"))
    groups = doc["hooks"]["preToolUse" if harness == "cursor" else "PreToolUse"]
    return [(g["matcher"], h["command"], h.get("timeout")) for g in groups for h in g.get("hooks", [g]) if "t3_text_gate.py" in h["command"]]


_scripts = {}


def install(source, existing):
    if source not in _scripts:
        text = (ROOT / source).read_text()
        done = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "execute-template", "--override-data",
                               json.dumps({"profile": "personal", "hub": {"enabled": False}, "t3Hub": {"enabled": False}})], input=text, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        _scripts[source] = done.stdout
    with tempfile.NamedTemporaryFile("w", suffix=".sh") as script:  # the Codex installer runs itself again by name
        script.write(_scripts[source])
        script.flush()
        done = subprocess.run(["sh", script.name], input=existing, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


class Gate(unittest.TestCase):
    HARNESSES = ("claude", "codex", "cursor", "pi")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.hooks = self.home / ".local/share/agent-harness/hooks"
        self.hooks.mkdir(parents=True)
        for name in ("t3_text_gate.py", "t3_text_leak.py"):
            shutil.copy(HOOKS / name, self.hooks / name)
        shutil.copy(HOOKS / "executable_vouch_adapter.py", self.hooks / "vouch_adapter.py")
        (self.hooks.parent / "public-text-classes.json").write_text(public_text_table.render())
        self.checker = self.home / ".local/bin/public-text-check"
        self.checker.parent.mkdir(parents=True)
        shutil.copy(ROOT / "dot_local/bin/executable_public-text-check", self.checker)
        (self.home / "bin").mkdir()
        (self.home / "bin/gh").write_text(FAKE_GH)
        (self.home / "bin/gh").chmod(0o755)
        self.work = self.home / "work"
        self.work.mkdir()

    def remote(self, url):
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        subprocess.run(["git", "-C", str(self.work), "config", "remote.origin.url", url], check=True)

    def run_hook(self, harness, tool_name, tool_input, raw=None, **env):
        """(refusal text or None) as the harness would read the hook's answer. Pi's extension reads the gate's own exit codes."""
        raw = raw if raw is not None else json.dumps({"tool_name": tool_name, "tool_input": tool_input, "cwd": str(self.work)})
        command = ["/usr/bin/python3", "-I", str(self.hooks / "t3_text_gate.py"), "--harness", "pi"] if harness == "pi" else ["sh", "-c", COMMANDS[harness]]
        base = {k: v for k, v in os.environ.items() if not k.startswith(("T3_TEXT_", "PUBLIC_TEXT_", "XDG_", "AGENT_HARNESS_"))}
        done = subprocess.run(command, input=raw, capture_output=True, text=True, timeout=90, cwd=self.home,
                              env={**base, "HOME": str(self.home), "PATH": "%s:%s" % (self.home / "bin", os.environ["PATH"]), **env})
        self.output = done.stdout + done.stderr
        if harness == "cursor" and done.returncode == 0:
            answer = json.loads(done.stdout)
            self.assertEqual(answer["permission"], "deny")
            return answer["agent_message"]
        if done.returncode == 2 and harness != "cursor":
            return done.stderr
        self.assertEqual(done.returncode, {"cursor": 1, "pi": 10}.get(harness, 0), done.stderr)
        return None

    def call(self, harness, tool, args, **env):
        return [self.run_hook(harness, name, tool_input, **env) for name, tool_input in shell_names(harness, tool, args)]

    def rows(self):
        path = self.home / ".local/state/agent-harness/guard.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_text_kept_out(self, text):
        written = [p for p in self.home.rglob("*") if p.is_file() and ".local/share" not in str(p) and text in p.read_text(errors="replace")]
        self.assertEqual(written, [])
        self.assertNotIn(text, self.output)


class Refusals(Gate):
    def test_a_key_in_each_text_field_is_refused_in_every_harness_and_named_by_field_and_line_only(self):
        for harness in self.HARNESSES:
            for tool, (args, fields) in TOOL_FIELDS.items():
                with self.subTest(harness=harness, tool=tool):
                    for field in fields:
                        args = with_text(args, field, "First line.\r\nThe key is %s here." % KEY)
                    for refusal in self.call(harness, tool, args):
                        self.assertEqual(re.findall(r"^  (.+) line 2: key or token$", refusal, re.M), fields)
                        self.assertRegex(refusal, r"A false hit: post it with `pr-open`, `issue-open` or `gh` and PUBLIC_TEXT_SKIP=.*reason.*, which is logged")
                        row = self.rows()[-1]
                        self.assertEqual((row["action"], row["rule"], row["tool"], row["harness"]), ("refuse", "t3-text-leak", tool, harness))
                        self.assertEqual(row["matched"], [{"field": field, "line": 2, "class": "key or token"} for field in fields])
                        self.assert_text_kept_out(KEY)

    def test_every_hit_in_one_call_is_named(self):
        args = {"verdict": "comment", "body": "ok\nread /home/someone/notes", "comments": [{"path": "a", "line": 1, "body": "fine"}, {"path": "a", "line": 2, "body": KEY}]}
        (refusal,) = self.call("claude", "pull_request_review", args)
        self.assertIn("  body line 2: home path\n  comments[1].body line 1: key or token\n", refusal)

    def test_clean_text_passes_and_is_logged_without_the_text(self):
        cases = [("claude", tool) for tool in TOOL_FIELDS] + [(harness, "pull_request_review") for harness in self.HARNESSES if harness != "claude"]
        for harness, tool in cases:
            with self.subTest(harness=harness, tool=tool):
                self.assertEqual(set(self.call(harness, tool, TOOL_FIELDS[tool][0])), {None})
                self.assertEqual((self.rows()[-1]["action"], self.rows()[-1]["tool"]), ("allow", tool))
                self.assert_text_kept_out(CLEAN)

    def test_a_call_that_cannot_be_read_is_refused(self):
        for harness in self.HARNESSES:
            for args in ({"body": ["a list"]}, {"body": 7}):
                for refusal in self.call(harness, "pull_request_respond", args):
                    self.assertIn("could not be read", refusal)
        self.assertIn("could not be read", self.run_hook("claude", "mcp__t3-code__pull_request_review", {"comments": json.dumps([{"body": KEY}])}))
        broken = '{"tool_name":"mcp__t3-code__comment_on_issue","tool_input":{"body":"%s' % KEY
        for harness in self.HARNESSES:
            self.assertIn("could not be read", self.run_hook(harness, None, None, raw=broken))
            self.assert_text_kept_out(KEY)


class Untouched(Gate):
    def test_another_tool_and_a_call_with_no_text_pass_with_nothing_run_or_logged(self):
        self.checker.unlink()
        for harness in self.HARNESSES:
            for tool, args in NO_TEXT:
                with self.subTest(harness=harness, tool=tool):
                    self.assertEqual(set(self.call(harness, tool, args)), {None})
            for name, args in (("mcp__t3-code__t3_thread_send", {"message": KEY}), ("mcp__github__create_issue", {"title": KEY}), ("Bash", {"command": "echo " + KEY})):
                if harness != "cursor":
                    self.assertIsNone(self.run_hook(harness, name, args))
        for raw_args in ({"namespace": "github", "toolName": "create_issue", "arguments": {"title": KEY}}, {"namespace": "x", "toolName": "y", "arguments": "{"}):
            self.assertIsNone(self.run_hook("cursor", "CallDynamicTool", raw_args))
        self.assertEqual(self.rows(), [])


class Broken(Gate):
    def refused_only_with_text(self, reason, **env):
        for harness in ("claude", "codex", "cursor"):
            with self.subTest(harness=harness):
                for refusal in self.call(harness, "pull_request_respond", {"body": CLEAN}, **env):
                    self.assertIn(reason, refusal)
                for tool, args in NO_TEXT:
                    self.assertEqual(set(self.call(harness, tool, args, **env)), {None})

    def test_a_missing_checker(self):
        self.checker.unlink()
        self.refused_only_with_text("public-text-check is missing")
        self.assertIn('T3_TEXT_LEAK_OFF="reason"', self.output + self.call("claude", "pull_request_respond", {"body": CLEAN})[0])
        self.assertEqual((self.rows()[-1]["action"], self.rows()[-1]["rule"]), ("error", "t3-text-leak"))

    def test_a_checker_that_fails(self):
        (self.hooks.parent / "public-text-classes.json").unlink()
        self.refused_only_with_text("could not check the text (exit 2")

    def test_a_missing_check_file(self):
        (self.hooks / "t3_text_leak.py").unlink()
        self.refused_only_with_text("the check broke: ModuleNotFoundError")

    def test_a_missing_or_crashing_gate(self):
        for text in (None, "syntax error here", "raise SystemExit(1)", "import os; os.kill(os.getpid(), 9)"):
            gate = self.hooks / "t3_text_gate.py"
            gate.unlink() if text is None else gate.write_text(text)
            self.refused_only_with_text("the check of its public text did not run")
            for body in (CLEAN, 'T3 has {"namespace": "t3-code", "toolName": "create_issue"}'):
                self.assertIsNone(self.run_hook("cursor", "CallDynamicTool", {"namespace": "x", "toolName": "create_issue", "arguments": {"body": body}}))

    def test_a_checker_that_hangs_is_stopped_with_everything_it_started(self):
        leak = self.hooks / "t3_text_leak.py"
        leak.write_text(leak.read_text().replace("TIMEOUT_S = 25", "TIMEOUT_S = 1"))
        # The process it starts holds a pipe open, so the pipe ends when that process does.
        os.mkfifo(self.home / "alive")
        alive = os.open(self.home / "alive", os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, alive)
        (self.home / "bin/gh").write_text('#!/bin/sh\nexec 9>"$HOME/alive"\necho up >&9\nexec sleep 300\n')
        self.assertIn("did not finish", self.call("claude", "pull_request_respond", {"body": CLEAN})[0])
        self.assertEqual(os.read(alive, 100), b"up\n")
        self.assertTrue(select.select([alive], [], [], 5)[0], "the process it started still runs")
        self.assertEqual(os.read(alive, 100), b"")


class OffSwitch(Gate):
    def test_the_switch_lets_the_call_through_and_logs_the_reason(self):
        self.assertEqual(self.call("codex", "pull_request_respond", {"body": KEY}, T3_TEXT_LEAK_OFF="the table is wrong"), [None])
        row = self.rows()[-1]
        self.assertEqual((row["action"], row["rule"], row["reason"]), ("off", "t3-text-leak", "the table is wrong"))
        self.assert_text_kept_out(KEY)

    def test_the_skip_of_the_other_doors_does_not_open_this_one(self):
        self.assertIn("key or token", self.call("codex", "pull_request_respond", {"body": KEY}, PUBLIC_TEXT_SKIP="left over")[0])

    def test_an_empty_list_of_checks_lets_every_harness_send(self):
        gate = self.hooks / "t3_text_gate.py"
        gate.write_text(gate.read_text().replace('CHECKS = ("leak",)', "CHECKS = ()"))
        for harness in self.HARNESSES:
            tool_name, args = shell_names(harness, "pull_request_respond", {"number": 5, "body": KEY})[0]
            with self.subTest(harness=harness):
                self.assertIsNone(self.run_hook(harness, tool_name, args))

    def test_a_second_check_is_a_file_and_one_name_with_its_own_switch_and_rows(self):
        gate = self.hooks / "t3_text_gate.py"
        gate.write_text(gate.read_text().replace('CHECKS = ("leak",)', 'CHECKS = ("leak", "header")'))
        (self.hooks / "t3_text_header.py").write_text("def check(call):\n    return ('Add the header.' if call.tool == 'create_issue' else None), {'fields': len(call.texts)}\n")
        self.assertIn("t3-text-header: create_issue was not sent. Add the header.", self.call("claude", "create_issue", {"title": CLEAN})[0])
        self.assertEqual([(r["rule"], r["action"]) for r in self.rows()], [("t3-text-leak", "allow"), ("t3-text-header", "refuse")])
        self.assertEqual(self.call("claude", "create_issue", {"title": CLEAN}, T3_TEXT_HEADER_OFF="x"), [None])
        both = self.call("claude", "create_issue", {"title": KEY})[0]
        self.assertTrue("t3-text-leak" in both and "t3-text-header" in both)


class Repository(Gate):
    """Which repository the text is for decides whether it is read: only one that GitHub says is private is not."""

    def assert_repo(self, slug, tool="pull_request_respond", **args):
        refusal = self.call("claude", tool, {"body": KEY, **args})[0]
        self.assertEqual(refusal is None, slug == "acme/private", args)
        self.assertEqual(self.rows()[-1]["repo"], slug)
        self.assertEqual((self.home / "gh-asked").read_text().splitlines()[-1], "repos/" + slug)

    def test_the_call_names_it(self):
        self.remote("https://github.com/acme/public.git")
        self.assert_repo("acme/private", repository="acme/private")
        self.assert_repo("acme/private", repository="https://github.com/acme/private")
        self.assert_repo("acme/private", "comment_on_issue", url="https://github.com/acme/private/issues/7")
        self.assert_repo("acme/private", "comment_on_issue", key="acme/private#7")

    def test_an_argument_the_tool_does_not_have_says_nothing(self):
        self.remote("https://github.com/acme/public.git")
        for tool, extra in (("pull_request_create", ("repository", "url", "scope", "key")), ("pull_request_respond", ("url", "scope", "key")),
                            ("create_issue", ("repository", "url", "key")), ("comment_on_issue", ("repository", "scope"))):
            self.assert_repo("acme/public", tool, **dict.fromkeys(extra, "acme/private"))
        self.assert_repo("acme/private", "create_issue", scope="acme/private")

    def test_else_the_remote_of_the_working_folder(self):
        for url in ("https://github.com/acme/private.git", "git@github.com:acme/private.git", "ssh://git@github.com/acme/private", "https://user@github.com/acme/private/"):
            self.remote(url)
            self.assert_repo("acme/private")
        self.assert_repo("acme/private", "comment_on_issue", key="#7")

    def test_what_cannot_be_told_is_checked_as_public(self):
        unknown = "unknown.invalid/unknown"
        self.assert_repo(unknown)  # no git repository
        for url in ("https://git.example.test/acme/private.git", "https://notgithub.com/acme/private", "acme/private"):
            self.remote(url)
            self.assert_repo(unknown)
        self.remote("https://github.com/acme/private.git")
        self.assert_repo(unknown, environmentId="another-machine")
        self.assert_repo(unknown, "create_issue", projectId="another-project")
        self.assert_repo(unknown, "comment_on_issue", key="ABC-7")
        self.assert_repo(unknown, "comment_on_issue", url="https://tracker.example.test/acme/private")


class Installers(unittest.TestCase):
    def test_every_harness_watches_exactly_the_tools_of_the_gate(self):
        for harness, name in (("claude", "mcp__t3-code__%s"), ("claude", "mcp__t3_code__%s"), ("codex", "mcp__t3_code__%s"), ("codex", "mcp__t3-code__%s"), ("cursor", "MCP:%s")):
            ((matcher, _, timeout),) = installed(harness)
            self.assertEqual(timeout, 60)
            self.assertEqual([t for t in TOOL_FIELDS if not re.search(matcher, name % t)], [], harness)
            self.assertEqual([t for t in ("pull_request_merge", "pull_request_read", "t3_create_issue", "create_issues") if re.search(matcher, name % t)], [], harness)
            self.assertEqual(sorted(re.search(r"\(((?:[a-z_]+\|)+[a-z_]+)\)", matcher).group(1).split("|")), sorted(TOOL_FIELDS), harness)
        pi = (ROOT / "dot_pi/private_agent/extensions/t3-text-gate/index.ts").read_text()
        self.assertEqual(sorted(re.search(r"__\(([a-z_|]+)\)\$/", pi).group(1).split("|")), sorted(TOOL_FIELDS))
        gate = (HOOKS / "t3_text_gate.py").read_text()
        self.assertEqual(sorted(re.findall(r'^    "([a-z_]+)": \(', gate, re.M)), sorted(TOOL_FIELDS))

    def test_a_changed_codex_entry_is_replaced_in_place_and_a_second_run_changes_nothing(self):
        source = "dot_codex/modify_hooks.json.tmpl"
        doc = json.loads(install(source, "{}"))
        groups = doc["hooks"]["PreToolUse"]
        (at,) = [i for i, g in enumerate(groups) if "t3_text_gate.py" in g["hooks"][0]["command"]]
        want = groups[at]
        other = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "echo mine"}]}
        for old in ({**want, "matcher": "^old$"}, {**want, "hooks": [{**want["hooks"][0], "command": 'python3 "$HOME/hooks/t3_text_gate.py"'}]}):
            doc["hooks"]["PreToolUse"] = groups[:at] + [old, other] + groups[at + 1:]
            once = install(source, json.dumps(doc))
            self.assertEqual(json.loads(once)["hooks"]["PreToolUse"], groups[:at] + [want, other] + groups[at + 1:])
            self.assertEqual(install(source, once), once)

    def test_a_second_claude_or_cursor_install_changes_nothing(self):
        for source in ("dot_claude/modify_settings.json.tmpl", "dot_cursor/modify_hooks.json.tmpl"):
            once = install(source, "{}")
            self.assertEqual(install(source, once), once)

    def test_codex_is_told_to_trust_the_command_it_is_given(self):
        text = (ROOT / "run_after_90_codex_hook_trust.sh.tmpl").read_text()
        done = subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "execute-template", "--override-data", '{"profile": "personal"}'],
                              input=text, capture_output=True, text=True, timeout=60)
        self.assertIn("T3_TEXT_CMD='%s'" % installed("codex")[0][1].replace("'", "'\\''"), done.stdout)

    def test_a_row_that_covers_a_title_covers_a_commit_message_too(self):
        # the leak check reads a title as a commit message, so a row for titles alone would be missed
        for row in json.loads(public_text_table.render())["classes"]:
            surfaces = row.get("surfaces", ["title", "commit"])
            self.assertFalse("title" in surfaces and "commit" not in surfaces, row["name"])


COMMANDS = {harness: installed(harness)[0][1] for harness in ("claude", "codex", "cursor")}

if __name__ == "__main__":
    unittest.main()
