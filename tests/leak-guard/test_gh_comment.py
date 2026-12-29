"""The gh wrapper refuses an agent's GitHub comment without the agent-written header (gh_comment.py, gh_comment_check.py, gh_agent_header.py). docs/gh-wrapper.md.

Each call goes through the installed layout (bin/gh next to lib/) as a caller's does, with a fake real gh that records what reaches it. Every test says itself whether a
harness marker is set: WrapperBase.env drops all of them, so the answers are the same in CI, on kgate and in an agent's shell.
    python3 tests/leak-guard/test_gh_comment.py
"""
import json
import os
import subprocess
import sys
import unittest

from test_gh_wrapper import HARNESS_MARKERS, LIB, ROOT, WrapperBase

sys.path.insert(0, str(LIB))
sys.path.append(str(ROOT / "tests/support"))
import public_text_table      # noqa: E402
import gh_agent_header as H      # noqa: E402
import gh_comment_check as K      # noqa: E402

HEAD = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo-login\n\n"
GOOD, BARE = HEAD + "Fixed in the last push.", "Fixed in the last push. SECRETWORD"
AGENT = {"CLAUDECODE": "1"}
TOOL, HAND = "pr-thread-reply --repo", "> 🤖 Agent-assisted reply for @LOGIN"
ISSUE_COMMENTS = "repos/o/r/issues/5/comments"
LOOKUPS = """import json, os, sys
if sys.argv[2:3] == ["view"] and sys.argv[-2:] == ["--json", "url"]:
    if sys.argv[1] not in ("issue", "pr"):
        sys.exit("fake gh: bad group: " + sys.argv[1])
    if os.environ.get("OVERWRITE_ON_LOOKUP"):
        p, _, txt = os.environ["OVERWRITE_ON_LOOKUP"].partition("=")
        open(p, "w").write(txt)
    target = sys.argv[3] if len(sys.argv) > 3 and not sys.argv[3].startswith("-") else "5"
    if target not in ("5", "https://github.com/o/r/issues/5", "https://github.com/o/r/pull/5"):
        sys.exit("fake gh: no such number: " + target)
    if target.startswith("https://"):
        print(json.dumps({"url": target}))
        sys.exit(0)
    said = sys.argv[sys.argv.index("-R") + 1] if "-R" in sys.argv else os.environ.get("GH_REPO") or "someone/other"
    print(json.dumps({"url": "https://github.com/%s/issues/5" % said}) if said != "o/gone" else "")
    sys.exit(0)
if sys.argv[1:2] == ["api"] and sys.argv[2:3] == ["repos/{owner}/{repo}"]:
    said = os.environ.get("GH_REPO") or "o/r"
    print(json.dumps({"full_name": said}) if said != "o/gone" else "")
    sys.exit(0)
if sys.argv[1:2] == ["api"] and sys.argv[2:3] == ["repos/{owner}/{owner}"]:
    owner = (os.environ.get("GH_REPO") or "o/r").split("/")[0]
    print(json.dumps({"full_name": "%s/%s" % (owner, owner)}))
    sys.exit(0)
if sys.argv[1:2] == ["api"] and sys.argv[2:3] == ["repositories/77"]:
    print(json.dumps({"full_name": "o/r"}))
    sys.exit(0)
if sys.argv[1:2] == ["api"] and sys.argv[2:3] == ["repositories/99"]:
    sys.exit(1)
if sys.argv[1:3] == ["api", "graphql"] and any(a.startswith("id=") for a in sys.argv[3:]):
    nid = next(a[3:] for a in sys.argv[3:] if a.startswith("id="))
    repo = {"NODE_PRIVATE": "o/hidden", "NODE_PUBLIC": "o/r", "DC_PRIVATE": "o/hidden", "DC_PUBLIC": "o/r"}.get(nid)
    if nid.startswith("DC_"):
        print(json.dumps({"data": {"node": {"discussion": {"repository": {"nameWithOwner": repo}}} if repo else None}}))
    else:
        print(json.dumps({"data": {"node": {"repository": {"nameWithOwner": repo}} if repo else None}}))
    sys.exit(0)
if sys.argv[1:2] == ["api"] and sys.argv[2:3] in (["repos/o/hidden"], ["repos/o/r"], ["repos/o/o"], ["repos/someone/other"]):
    if os.environ.get("OVERWRITE_ON_LOOKUP"):
        p, _, txt = os.environ["OVERWRITE_ON_LOOKUP"].partition("=")
        open(p, "w").write(txt)
    print("true" if sys.argv[2] == "repos/o/hidden" else "false")
    sys.exit(0)
if sys.argv[1:2] == ["api"] and sys.argv[2:3] == ["repos/unknown.invalid/unknown"]:
    sys.exit(1)
_snaps = {}
for _a in sys.argv[1:]:
    for _cand in (_a.partition("=@")[2], _a.partition("=")[2], _a):
        if "gh-checked-" in _cand and os.path.isfile(_cand):
            with open(_cand) as _f:
                _snaps[_cand] = _f.read()
            break
if _snaps:
    with open(os.path.join(os.environ["FAKE"], "snaps.json"), "w") as _f:
        _f.write(json.dumps(_snaps))
"""


def mutation(name, fields='body: "%s"', args=None):
    return "mutation { x: %s(input: {%s}) { clientMutationId } }" % (name, args if args is not None else 'subjectId: "I", ' + fields)


class Comments(WrapperBase):
    def setUp(self):
        super().setUp()
        self.switch("on")
        gh = self.realbin / "gh"      # what the word check of a closing note asks: which repository the call goes to, and whether it is private. Not part of the call under test
        gh.write_text(gh.read_text().replace("import json, os, sys\n", LOOKUPS, 1))
        self.checker('#!/bin/sh\nexit 0\n')

    def checker(self, text):
        path = self.cbin / "public-text-check"
        path.write_text(text)
        path.chmod(0o755)

    def switch(self, value):
        d = self.home / ".config" / "gh-wrapper"
        d.mkdir(parents=True, exist_ok=True)
        (d / "policy").write_text(value + "\n")

    def run_gh(self, *args, env=AGENT, **kw):
        self.reset()
        (self.fake / "snaps.json").unlink(missing_ok=True)
        return self.gh(*args, cwd=self.other_cwd, env=env, **kw)

    def snaps(self):
        p = self.fake / "snaps.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def body(self, text):
        return self.file("text-%d" % len(list(self.files.iterdir())), text)

    def doc(self, value):
        return self.body(json.dumps(value))

    def refused(self, done, *says):
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(self.real_calls(), [], "the real gh ran")
        self.assertIn("gh-wrapper: refused `gh ", done.stderr)
        for text in says:
            self.assertIn(text, done.stderr)
        self.assertNotIn("SECRETWORD", done.stderr)

    def passed(self, done, args, allow_warn=False):
        self.assertEqual(done.returncode, 0, done.stderr)
        if allow_warn:
            self.assertTrue(done.stderr.endswith("real gh err\n"), done.stderr)
        else:
            self.assertEqual(done.stderr, "real gh err\n")
        calls = [c["argv"] for c in self.real_calls()]
        self.assertEqual(len(calls), 1, calls)
        actual, expected = calls[0], list(args)
        self.assertEqual(len(actual), len(expected), (actual, expected))
        snaps = self.snaps()
        for got, want in zip(actual, expected):
            if got == want:
                continue
            self.assertIn("gh-checked-", got, (got, want))
            snap_path = next((c for c in (got.partition("=@")[2], got.partition("=")[2], got) if "gh-checked-" in c), None)
            orig_path = next((c for c in (want.partition("=@")[2], want.partition("=")[2], want) if os.path.isfile(c)), None)
            self.assertIsNotNone(snap_path)
            self.assertIsNotNone(orig_path)
            self.assertEqual(got.replace(snap_path, orig_path), want)
            with open(orig_path) as handle:
                self.assertEqual(snaps.get(snap_path), handle.read())
            self.assertFalse(os.path.exists(snap_path), "snapshot was not cleaned up")

    def policy_log(self):
        path = self.home / ".local" / "state" / "gh-wrapper" / "policy.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def last(self):
        r = self.policy_log()[-1]
        return r["rule"], r["outcome"], r["reason"], r["marker"]


class CommandLine(Comments):
    def test_a_comment_changed_after_a_check_is_checked_again_at_posting_and_clean_text_posts(self):
        """An agent checks a comment, then changes the file and posts it: the new text is checked at posting time, and a made-up private word stops it. A clean comment posts as today."""
        self.checker((ROOT / "dot_local/bin/executable_public-text-check").read_text())
        classes, terms = self.body(public_text_table.render()), self.body("host name\tzebra-host\n")
        env = dict(AGENT, PUBLIC_TEXT_CLASSES_FILE=classes, PUBLIC_TEXT_TERMS_FILE=terms)
        secret = GOOD.replace("the last push", "zebra-host")
        path = self.body(GOOD)
        # First check passes on clean text, as a pre-check would.
        pre = subprocess.run([str(self.cbin / "public-text-check"), "--repo", "o/r", "--file", "comment=" + path], env=self.env(env), capture_output=True, text=True, timeout=30)
        self.assertEqual(pre.returncode, 0, pre.stderr)
        # File changes before posting: every comment and review command stops the new private word.
        with open(path, "w") as handle:
            handle.write(secret)
        for args in (["pr", "comment", "5", "--body-file", path], ["issue", "comment", "5", "--body-file", path], ["pr", "review", "5", "--comment", "--body-file", path],
                     ["pr", "comment", "--body-file", path], ["pr", "comment", "5", "--edit-last", "--body", secret], ["pr", "review", "5", "--approve", "--body", secret]):
            with self.subTest(args=args):
                done = self.run_gh(*args, env=env)
                self.refused(done, "its text was not passed", "comment:4: host name")
                self.assertNotIn("zebra", done.stderr)
                self.assertEqual(self.last(), ("private-words", "refused", "private-words", True))
        # A private repository passes; GH_REPO naming a public repository stops it; URL overrides; PUBLIC_TEXT_SKIP lets a false hit pass; no marker passes.
        for args in (["pr", "comment", "5", "-R", "o/hidden", "--body-file", path], ["pr", "review", "5", "--comment", "-R", "o/hidden", "--body-file", path]):
            self.passed(self.run_gh(*args, env=env), args)
        comment = ["pr", "comment", "5", "--body-file", path]
        self.passed(self.run_gh(*comment, env=dict(env, GH_REPO="o/hidden")), comment)
        self.refused(self.run_gh(*comment, env=dict(env, GH_REPO="o/r")), "for o/r", "comment:4: host name")
        self.refused(self.run_gh("pr", "comment", "https://github.com/o/r/pull/5", "--body-file", path, env=dict(env, GH_REPO="o/hidden")), "for o/r", "comment:4: host name")
        self.passed(self.run_gh(*comment, env=dict(env, PUBLIC_TEXT_SKIP="a made-up word")), comment, allow_warn=True)
        self.assertEqual(self.last(), ("private-words", "allowed", "skipped", True))
        self.passed(self.run_gh(*comment, env={k: v for k, v in env.items() if k not in AGENT}), comment)
        # Missing private-terms file forwards the warning to stderr and logs missing-terms.
        missing_done = self.run_gh("pr", "comment", "5", "--body", GOOD, env=dict(env, PUBLIC_TEXT_TERMS_FILE=str(self.files / "no-terms")))
        self.passed(missing_done, ["pr", "comment", "5", "--body", GOOD], allow_warn=True)
        self.assertIn("private-terms file", missing_done.stderr)
        self.assertEqual(self.last(), ("private-words", "allowed", "missing-terms", True))
        # File rewritten during the repository/visibility lookup still posts the exact checked snapshot, and the snapshot is cleaned up.
        with open(path, "w") as handle:
            handle.write(GOOD)
        raced = self.run_gh("pr", "comment", "5", "--body-file", path, env=dict(env, OVERWRITE_ON_LOOKUP="%s=%s" % (path, secret)))
        self.assertEqual(raced.returncode, 0, raced.stderr)
        with open(path) as handle:
            self.assertEqual(handle.read(), secret)
        snaps = self.snaps()
        self.assertEqual(list(snaps.values()), [GOOD])
        for sp in snaps:
            self.assertFalse(os.path.exists(sp))
        # Clean text posts as today.
        with open(path, "w") as handle:
            handle.write(GOOD)
        for args in (["pr", "comment", "5", "--body-file", path], ["issue", "comment", "5", "--body-file", path], ["pr", "review", "5", "--comment", "--body-file", path]):
            with self.subTest(clean=args):
                self.passed(self.run_gh(*args, env=env), args)
        # gh discussion comment is checked for private words (inline, file with snapshot, URL, node ID, -R, --edit, --delete passes).
        with open(path, "w") as handle:
            handle.write(secret)
        for args in (["discussion", "comment", "12", "-R", "o/r", "--body", "On zebra-host."],
                     ["discussion", "comment", "12", "-R", "o/r", "--body-file", path],
                     ["discussion", "comment", "https://github.com/o/r/discussions/12", "--body", "On zebra-host."],
                     ["discussion", "comment", "DC_PUBLIC", "--edit", "--body", "On zebra-host."],
                     ["discussion", "--edit", "DC_PUBLIC", "comment", "--body", "On zebra-host."],      # --edit + target before comment
                     ["--edit", "DC_PUBLIC", "discussion", "comment", "--body", "On zebra-host."],      # --edit + target before discussion
                     ["-F", path, "discussion", "comment", "12", "-R", "o/r"],      # leading flag before discussion
                     ["--body", "--help", "discussion", "comment", "12", "-R", "o/r", "--body", "On zebra-host."],      # --help as flag value, not help
                     ["--help", "discussion", "comment", "12", "-R", "o/r", "--help=false", "--body", "On zebra-host."],      # --help switched off
                     ["--frobnicate", "x", "discussion", "comment", "12", "-R", "o/r", "--body", "Clean."],      # unknown leading flag
                     ["discussion", "comment", "12", "-R", "o/r", "--body", ""],    # empty body would open editor
                     ["discussion", "comment", "12", "-R", "o/r", "-b", "Draft", "--body", ""],    # empty final body overrides draft and opens editor
                     ["discussion", "comment", "12", "-R", "o/r"]):      # no body -> interactive editor refused
            with self.subTest(discussion_refused=args):
                self.refused(self.run_gh(*args, env=env))
        for args in (["discussion", "comment", "12", "-R", "o/r", "--body", "Clean discussion comment."],
                     ["discussion", "comment", "12", "-R", "o/r", "--body", "", "-b", "Clean override."],
                     ["--help", "discussion", "comment", "12", "-R", "o/r"],
                     ["-F", path, "discussion", "comment", "12", "-R", "o/r", "--help"],
                     ["-F", path, "discussion", "comment", "12", "-R", "o/r", "-h", "--web"],
                     ["discussion", "-h", "comment", "12", "-R", "o/r", "--web"],
                     ["--body", "--help", "discussion", "comment", "12", "-R", "o/r", "--help"],
                     ["discussion", "--edit", "DC_PUBLIC", "comment", "--help"],
                     ["discussion", "comment", "12", "-R", "o/hidden", "--body", "On zebra-host."],
                     ["discussion", "comment", "DC_PRIVATE", "--edit", "--body", "On zebra-host."],
                     ["discussion", "--edit", "DC_PRIVATE", "comment", "--body", "On zebra-host."],
                     ["discussion", "comment", "DC_PUBLIC", "--delete", "--yes"]):
            with self.subTest(discussion_passed=args):
                self.passed(self.run_gh(*args, env=env), args)
        self.assertNotIn("zebra", json.dumps(self.policy_log()))

    def test_an_agents_comment_without_the_header_is_refused_and_with_it_reaches_gh(self):
        self.refused(self.run_gh("pr", "comment", "5", "--body", BARE), TOOL)
        for args in (["pr", "comment", "5", "--body", GOOD], ["pr", "comment", "5", "--body-file", self.body(GOOD)]):
            self.passed(self.run_gh(*args), args)

    def test_every_command_that_sends_a_comment_is_judged_and_the_refusal_names_the_way_to_send_it(self):
        for args, says in ((["pr", "comment", "5"], (TOOL,)), (["issue", "comment", "5"], (HAND, "--body-file FILE")),
                           (["pr", "comment", "5", "--edit-last"], (HAND, "--body-file FILE")), (["pr", "review", "5", "--comment"], (HAND, "--body-file FILE")),
                           (["pr", "review", "5", "-r"], (HAND,)), (["pr", "review", "5", "--approve"], (HAND,)), (["-R", "o/r", "pr", "comment", "5"], (TOOL,)),
                           (["pr", "-R", "o/r", "comment", "5"], (TOOL,))):
            for flag, bare, good in (("--body", BARE, GOOD), ("-F", self.body(BARE), self.body(GOOD))):
                with self.subTest(args=args, flag=flag):
                    self.refused(self.run_gh(*args, flag, bare), "does not start with the agent-written header", *says)
                    self.passed(self.run_gh(*args, flag, good), [*args, flag, good])

    def test_closing_and_reopening_notes_need_the_header_and_a_close_without_a_note_passes(self):
        for args in (["pr", "close", "5"], ["pr", "reopen", "5"], ["issue", "reopen", "5"], ["issue", "close", "5", "--reason", "not planned"]):
            with self.subTest(args):
                self.refused(self.run_gh(*args, "--comment", BARE), HAND, '--comment "$(cat FILE)"', "gh api user --jq .login")
                self.passed(self.run_gh(*args, "-c", GOOD), [*args, "-c", GOOD])
        for args in (["pr", "close", "5"], ["issue", "reopen", "5"], ["pr", "close", "5", "--comment", ""]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)

    def test_a_closing_note_with_a_private_word_is_refused_and_a_clean_one_is_posted(self):
        self.checker((ROOT / "dot_local/bin/executable_public-text-check").read_text())
        classes, terms = self.body(public_text_table.render()), self.body("zebra-host\n")
        env = dict(AGENT, PUBLIC_TEXT_CLASSES_FILE=classes, PUBLIC_TEXT_TERMS_FILE=terms)
        secret = GOOD.replace("the last push", "zebra-host")
        for args in (["pr", "close", "5"], ["pr", "reopen", "5"], ["issue", "reopen", "5"], ["issue", "close", "5", "--reason", "not planned"]):
            with self.subTest(args):
                done = self.run_gh(*args, "-c", secret, env=env)
                self.refused(done, "its note was not passed", "comment:4: private term")
                self.assertNotIn("zebra", done.stderr)
                self.passed(self.run_gh(*args, "-c", GOOD, env=env), [*args, "-c", GOOD])
        hidden = ["issue", "reopen", "5", "-R", "o/hidden", "-c", secret]
        self.passed(self.run_gh(*hidden, env=env), hidden)
        reopen = ["issue", "reopen", "5", "-c", secret]
        self.passed(self.run_gh(*reopen, env=dict(env, GH_REPO="o/hidden")), reopen)
        self.refused(self.run_gh(*reopen, env=dict(env, GH_REPO="o/r")), "for o/r")
        self.refused(self.run_gh("issue", "reopen", "-c", secret, "https://github.com/o/r/issues/5", env=env), "comment:4: private term")
        self.refused(self.run_gh("issue", "reopen", "6", "-c", GOOD, env=env), "gh does not say which repository")
        self.passed(self.run_gh(*reopen, env=dict(env, PUBLIC_TEXT_SKIP="a made-up word")), reopen, allow_warn=True)
        self.passed(self.run_gh(*reopen, env={k: v for k, v in env.items() if k not in AGENT}), reopen)      # a person types it
        self.assertNotIn("zebra", json.dumps(self.policy_log()))

    def test_a_note_that_cannot_be_checked_is_refused(self):
        reopen = ["issue", "reopen", "5", "-c", GOOD]
        self.refused(self.run_gh(*reopen, "-R", "o/gone"), "gh does not say which repository")
        self.assertEqual(self.last(), ("private-words", "refused", "repository-unknown", True))
        (self.cbin / "public-text-check").unlink()
        self.refused(self.run_gh(*reopen), "public-text-check did not run (FileNotFoundError)")
        self.assertEqual(self.last(), ("private-words", "refused", "check-not-run", True))
        self.passed(self.run_gh("issue", "reopen", "5"), ["issue", "reopen", "5"])

    def test_a_note_that_cannot_be_saved_for_the_check_is_refused(self):
        """The wrapper runs as a process that may write no byte to any file, as on a full disk."""
        done = subprocess.run(["sh", "-c", 'ulimit -f 0; exec "$@"', "sh", str(self.wbin / "gh"), "issue", "reopen", "5", "-c", GOOD], cwd=self.other_cwd, env=self.env(AGENT),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.refused(done, "public-text-check did not run (FileNotFoundError)")
        self.assertEqual(done.stdout, "")

    def test_the_close_rule_still_decides_first_and_the_header_does_not_open_it(self):
        for text in (BARE, GOOD):
            done = self.run_gh("issue", "close", "5", "--comment", text)
            self.assertEqual(done.returncode, 1)
            self.assertIn("an issue closes only with a merged pull request linked to it", done.stderr)
            self.assertNotIn("header", done.stderr)

    def test_reads_help_deletions_and_an_approval_without_text_pass_and_are_not_logged(self):
        for args in (["pr", "view", "5", "--comments"], ["pr", "comment", "--help"], ["pr", "comment", "5", "--delete-last", "--yes"], ["pr", "review", "5", "--approve"],
                     ["pr", "review", "5", "-a", "--body", " "], ["pr", "edit", "5", "--add-label", "x"], ["issue", "edit", "5", "--body", BARE],
                     ["pr", "ready", "5"], ["api", "-X", "DELETE", "repos/o/r/issues/comments/7"], ["api", ISSUE_COMMENTS], ["api", "--help"],
                     ["api", "-X", "GET", ISSUE_COMMENTS, "-f", "per_page=5"]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)
        self.assertEqual(self.policy_log(), [])

    def test_help_passes_on_every_covered_command_and_help_switched_off_is_a_post(self):
        for args in (["pr", "comment"], ["issue", "comment"], ["pr", "review"], ["pr", "close"], ["pr", "reopen"], ["issue", "close"], ["issue", "reopen"], ["api", ISSUE_COMMENTS]):
            text = ["-f", "body=" + BARE] if args[0] == "api" else ["5", "--comment", BARE] if args[1] in ("close", "reopen") and args != ["issue", "close"] else \
                ["5", "--reason", "not planned", "--comment", BARE] if args[1] == "close" else ["5", "--body", BARE]
            for asked in (["-h"], ["--help"], [*text, "-h"], [*text, "--help=false", "--help"]):
                with self.subTest(args=args, asked=asked):
                    self.passed(self.run_gh(*args, *asked), [*args, *asked])
            for off in (["--help=false"], ["-h=false"], ["--help", "--help=0"]):
                with self.subTest(args=args, off=off):
                    self.refused(self.run_gh(*args, *text, *off))

    def test_text_the_wrapper_cannot_read_is_refused_and_standard_input_is_left_alone(self):
        fifo = str(self.files / "fifo")
        os.mkfifo(fifo)      # opening it would hang: nothing writes to it
        for args, says in ((["pr", "comment", "5", "--body-file", "-"], "standard input or a pipe"), (["issue", "comment", "5", "-F", "/dev/stdin"], "standard input or a pipe"),
                           (["pr", "review", "5", "-c", "-F", fifo], "standard input or a pipe"), (["pr", "comment", "5"], "has no text"),
                           (["pr", "comment", "5", "--editor"], "editor or the browser"), (["issue", "comment", "5", "--web"], "editor or the browser"),
                           (["pr", "review", "5"], "has no text"), (["pr", "comment", "5", "--attach", "x.png"], "has no text"),
                           (["pr", "comment", "5", "--body-file", str(self.files / "gone")], "No such file"),
                           (["pr", "comment", "5", "--frobnicate", "--body", GOOD], "not in the wrapper's table"),
                           (["api", ISSUE_COMMENTS, "-F", "body=@-"], "standard input or a pipe"), (["api", ISSUE_COMMENTS, "--input", "-"], "standard input or a pipe"),
                           (["api", ISSUE_COMMENTS, "--input", fifo], "standard input or a pipe"), (["api", ISSUE_COMMENTS, "--input", self.body("body=x")], "not a JSON object")):
            with self.subTest(args):
                self.refused(self.run_gh(*args, stdin=GOOD, timeout=20), says, "FILE")
        source = (LIB / "gh_comment_check.py").read_text() + (LIB / "gh_comment.py").read_text() + (LIB / "gh_agent_header.py").read_text()
        self.assertNotIn("sys.stdin", source)

    def test_a_repeated_body_flag_cannot_hide_text_without_the_header(self):
        for values in ((GOOD, BARE), (BARE, GOOD)):
            with self.subTest(values):
                self.refused(self.run_gh("pr", "comment", "5", "--body", values[0], "--body", values[1]))


class Rest(Comments):
    def test_every_comment_endpoint_is_judged_in_every_form_of_the_path(self):
        for path, says in ((ISSUE_COMMENTS, TOOL), ("/repos/o/r/issues/5/comments", HAND), ("https://api.github.com/repos/o/r/issues/5/comments", HAND),
                           ("HTTPS://api.github.com/repos/o/r/issues/5/comments", HAND), ("https://ghe.test/api/v3/repos/o/r/issues/5/comments", HAND),
                           ("repos/{owner}/{repo}/issues/5/comments", HAND), ("repos/o/r/issues/5/comments?per_page=1", HAND), ("repos/o/r/issues/5/comments/", HAND),
                           ("repositories/77/issues/5/comments", HAND), ("repos/o/r/issues%2F5/comments", HAND), ("repos/o/r/pulls/../issues/5/comments", HAND),
                           ("repos/o/r/pulls/5/comments", TOOL), ("repos/o/r/pulls/5/comments/7/replies", TOOL)):
            with self.subTest(path):
                self.refused(self.run_gh("api", path, "-f", "body=" + BARE), says)      # the POST is implied by the field
                done = self.run_gh("api", path, "-f", "body=" + GOOD)
                if path.startswith("repositories/"):      # the leak guard of this fixture blocks a repository it cannot name; this check has let it go
                    self.assertIn("leak-guard gh: BLOCKED", done.stderr)
                else:
                    self.passed(done, ["api", path, "-f", "body=" + GOOD])

    def test_an_edit_is_judged_and_the_refusal_gives_the_header_and_not_the_reply_tool(self):
        for path in ("repos/o/r/issues/comments/7", "repos/o/r/pulls/comments/7", "repos/o/r/pulls/5/reviews/7"):
            for method in ("PATCH", "put"):
                with self.subTest(path=path, method=method):
                    done = self.run_gh("api", "-X", method, path, "-f", "body=" + BARE)
                    self.refused(done, HAND, "-F body=@FILE")
                    self.assertNotIn(TOOL, done.stderr)
                    self.assertEqual(self.run_gh("api", "-X", method, path, "-f", "body=" + GOOD).returncode, 0)

    def test_the_text_is_read_from_every_place_a_call_can_give_it(self):
        for make in (lambda t: ["-F", "body=" + t], lambda t: ["-F", "body=@" + self.body(t)], lambda t: ["--raw-field=body=" + t],
                     lambda t: ["--input", self.doc({"body": t})], lambda t: ["-X", "POST", "--input=" + self.doc({"body": t, "in_reply_to": 3})]):
            with self.subTest(make(GOOD)):
                self.refused(self.run_gh("api", ISSUE_COMMENTS, *make(BARE)))
                args = ["api", ISSUE_COMMENTS, *make(GOOD)]
                self.passed(self.run_gh(*args), args)
        self.refused(self.run_gh("api", ISSUE_COMMENTS, "-f", "body=@" + self.body(GOOD)))      # -f sends the words `@/path`, not the file
        self.refused(self.run_gh("api", ISSUE_COMMENTS, "--input", self.doc({"body": GOOD}), "-f", "body=" + BARE))
        self.refused(self.run_gh("api", ISSUE_COMMENTS + "?body=hello", "--input", self.doc({"body": GOOD})))
        self.refused(self.run_gh("api", ISSUE_COMMENTS, "-f", "text=" + GOOD), "names no `body`")

    def test_a_review_needs_the_header_on_its_main_text_also_with_only_line_comments(self):
        path = "repos/o/r/pulls/5/reviews"
        line = [{"path": "a", "line": 1, "body": "nit"}]
        for doc in ({"event": "COMMENT", "body": BARE}, {"event": "COMMENT", "comments": line}, {"event": "APPROVE", "comments": line}, {"comments": line},
                    {"event": "APPROVE", "body": BARE}, {"event": "REQUEST_CHANGES"}, {"event": "COMMENT", "body": "", "comments": line}):
            with self.subTest(doc):
                self.refused(self.run_gh("api", path, "--input", self.doc(doc)), HAND)
        for doc in ({"event": "COMMENT", "body": GOOD, "comments": line}, {"event": "APPROVE"}, {"event": "APPROVE", "body": GOOD}, {"event": "APPROVE", "comments": []}):
            with self.subTest(doc):
                self.assertEqual(self.run_gh("api", path, "--input", self.doc(doc)).returncode, 0)
        self.refused(self.run_gh("api", path, "-f", "event=COMMENT", "-f", "comments[][path]=a", "-f", "comments[][body]=nit"), "no main text")
        self.refused(self.run_gh("api", path + "/7/events", "-f", "event=COMMENT"), "no main text")
        self.assertEqual(self.run_gh("api", path + "/7/events", "-f", "event=APPROVE").returncode, 0)

    def test_other_writes_pass_whatever_their_text_and_descriptions_are_not_comments(self):
        for args in (["repos/o/r/issues/5", "-X", "PATCH", "-f", "body=" + BARE], ["repos/o/r/issues", "-f", "title=t", "-f", "body=" + BARE],
                     ["repos/o/r/pulls/5", "-X", "PATCH", "-f", "title=t"], ["repos/o/r/issues/5/labels", "-f", "labels[]=x"], ["repos/o/r/statuses/abc1234", "--input", "-"],
                     ["repos/o/r/issues/comments/7/reactions", "-f", "content=+1"], ["repos/o/r/contents/a%20b", "-X", "PUT", "-F", "content=@-"]):
            with self.subTest(args):
                self.passed(self.run_gh("api", *args), ["api", *args])
        self.assertEqual(self.policy_log(), [])

    def test_a_rest_comment_or_review_is_checked_for_private_words_inline_comments_included(self):
        self.checker((ROOT / "dot_local/bin/executable_public-text-check").read_text())
        classes, terms = self.body(public_text_table.render()), self.body("host name\tzebra-host\n")
        env = dict(AGENT, PUBLIC_TEXT_CLASSES_FILE=classes, PUBLIC_TEXT_TERMS_FILE=terms)
        secret = GOOD.replace("the last push", "zebra-host")
        for path in (ISSUE_COMMENTS, "repos/o/r/pulls/5/comments", "repos/o/r/issues/comments/7", "repos/{owner}/{repo}/issues/5/comments"):
            with self.subTest(path=path):
                done = self.run_gh("api", path, "-f", "body=" + secret, env=env)
                self.refused(done, "its text was not passed", "comment:4: host name")
                self.assertNotIn("zebra", done.stderr)
                self.passed(self.run_gh("api", path, "-f", "body=" + GOOD, env=env), ["api", path, "-f", "body=" + GOOD])
        # Private repository passes; GH_REPO drives {owner}/{repo}; unknown repository ID refuses.
        self.passed(self.run_gh("api", "repos/o/hidden/issues/5/comments", "-f", "body=" + secret, env=env), ["api", "repos/o/hidden/issues/5/comments", "-f", "body=" + secret])
        self.passed(self.run_gh("api", "repos/{owner}/{repo}/issues/5/comments", "-f", "body=" + secret, env=dict(env, GH_REPO="o/hidden")), ["api", "repos/{owner}/{repo}/issues/5/comments", "-f", "body=" + secret])
        # repos/{owner}/{owner} resolves to o/o (public), not the private o/hidden checkout.
        self.refused(self.run_gh("api", "repos/{owner}/{owner}/issues/5/comments", "-f", "body=" + secret, env=dict(env, GH_REPO="o/hidden")), "for o/o", "host name")
        self.refused(self.run_gh("api", "repositories/99/issues/5/comments", "-f", "body=" + GOOD, env=env), "gh does not say which repository")
        # Review inline comments are checked too, whether from --input JSON or repeated -f flags.
        reviews = "repos/o/r/pulls/5/reviews"
        review_doc = self.doc({"event": "COMMENT", "body": GOOD, "comments": [{"path": "a.py", "line": 1, "body": "On zebra-host."}]})
        self.refused(self.run_gh("api", reviews, "--input", review_doc, env=env), "host name")
        self.refused(self.run_gh("api", reviews, "-f", "event=COMMENT", "-f", "body=" + GOOD, "-f", "comments[][body]=On zebra-host.", "-f", "comments[][body]=clean", env=env), "host name")
        clean_doc = self.doc({"event": "COMMENT", "body": GOOD, "comments": [{"path": "a.py", "line": 1, "body": "Clean inline note."}]})
        self.passed(self.run_gh("api", reviews, "--input", clean_doc, env=env), ["api", reviews, "--input", clean_doc])
        self.passed(self.run_gh("api", reviews, "--input", review_doc, env=dict(env, PUBLIC_TEXT_SKIP="made-up")), ["api", reviews, "--input", review_doc], allow_warn=True)
        # Inline -F placeholders (brace and colon forms, including ASCII boundaries before non-ASCII text) and query-string placeholders in posted text are refused; non-text fields, -f and -F @file pass.
        for bad_ph in (GOOD + " {repo}", GOOD + " :repo", GOOD + " HEAD:branch", GOOD + " :owner", GOOD + " :repoの変更"):
            self.refused(self.run_gh("api", ISSUE_COMMENTS, "-F", "body=" + bad_ph, env=env), "placeholder")
        self.refused(self.run_gh("api", ISSUE_COMMENTS + "?body=" + GOOD.replace("\n", "%0A") + "+:repo", "-X", "POST", env=env), "placeholder")
        self.refused(self.run_gh("api", ISSUE_COMMENTS + "?body=" + GOOD.replace("\n", "%0A") + "+:repo%5Fdocs", "-X", "POST", env=env), "placeholder")
        encoded_brace = ["api", ISSUE_COMMENTS + "?body=" + GOOD.replace("\n", "%0A") + "+%7Brepo%7D", "-X", "POST"]
        self.passed(self.run_gh(*encoded_brace, env=env), encoded_brace)
        self.passed(self.run_gh("api", ISSUE_COMMENTS, "-f", "body=" + GOOD + " {repo} :repo", env=env), ["api", ISSUE_COMMENTS, "-f", "body=" + GOOD + " {repo} :repo"])
        self.passed(self.run_gh("api", ISSUE_COMMENTS, "-F", "other={repo}", "-f", "body=" + GOOD, env=env), ["api", ISSUE_COMMENTS, "-F", "other={repo}", "-f", "body=" + GOOD])
        ph_file = self.body(GOOD + " {repo} :branch")
        self.passed(self.run_gh("api", ISSUE_COMMENTS, "-F", "body=@" + ph_file, env=env), ["api", ISSUE_COMMENTS, "-F", "body=@" + ph_file])
        # Commit comments are checked for private words (without requiring the PR/issue header).
        self.refused(self.run_gh("api", "repos/o/r/commits/abc123/comments", "-f", "body=On zebra-host.", env=env), "host name")
        self.refused(self.run_gh("api", "-X", "PATCH", "repos/o/r/comments/7", "-f", "body=On zebra-host.", env=env), "host name")
        self.passed(self.run_gh("api", "repos/o/r/commits/abc123/comments", "-f", "body=Clean commit note.", env=env), ["api", "repos/o/r/commits/abc123/comments", "-f", "body=Clean commit note."])
        self.passed(self.run_gh("api", "repos/o/hidden/commits/abc123/comments", "-f", "body=On zebra-host.", env=env), ["api", "repos/o/hidden/commits/abc123/comments", "-f", "body=On zebra-host."])
        # Snapshot prevents TOCTOU on REST --input and -F body=@file.
        raced_file = self.body(GOOD)
        raced_api = self.run_gh("api", ISSUE_COMMENTS, "-F", "body=@" + raced_file, env=dict(env, OVERWRITE_ON_LOOKUP="%s=%s" % (raced_file, secret)))
        self.assertEqual(raced_api.returncode, 0, raced_api.stderr)
        self.assertEqual(list(self.snaps().values()), [GOOD])
        self.assertNotIn("zebra", json.dumps(self.policy_log()))

    def test_a_call_whose_method_or_path_cannot_be_told_is_refused(self):
        for args in (["api", ISSUE_COMMENTS, "--frobnicate"], ["-X", "POST", "api", ISSUE_COMMENTS, "-f", "body=" + GOOD], ["--method=POST", "api", ISSUE_COMMENTS],
                     ["api", ISSUE_COMMENTS, "-f"]):
            with self.subTest(args):
                self.refused(self.run_gh(*args), "method and path cannot be told", "Put `api` right after `gh`")
                self.assertEqual(self.last(), ("agent-header", "refused", "unreadable-call", True))
                self.passed(self.run_gh(*args, env={}), args)
        for args in (["--help", "api", ISSUE_COMMENTS], ["-i", "api", "x"]):      # gh shows help; here `api` is the value of -i for gh, as it is for -X
            with self.subTest(args):
                self.assertEqual(self.run_gh(*args, env={}).returncode, 0)


class FlagBeforeApi(Comments):
    """`gh -X GET api user`: gh runs `api` with the flags given before it. A call that can only read passes as it was typed; every other one is refused."""
    READS = (["-X", "GET", "api", "user"], ["--hostname", "github.com", "api", "user"], ["-XGET", "--hostname=github.com", "api", "user"], ["--method", "head", "api", "user"],
             ["--jq", ".login", "api", "-X", "GET", "user"], ["-X", "POST", "api", "user", "-X", "GET"], ["--paginate=true", "api", ISSUE_COMMENTS], ["--cache", "1h", "api", "user"],
             ["-X", "GET", "api", ISSUE_COMMENTS, "-f", "per_page=10"], ["--hostname", "github.com", "api", "graphql", "-f", "query={ viewer { login } }"],
             ["--hostname=github.com", "api", "graphql", "-f", "query=# a mutation\nquery { viewer { login } }"],
             ["--hostname=github.com", "api", "graphql", "-f", "query=query mutation { viewer { login } }"],
             ["--hostname=github.com", "api", "graphql", "-f", "query=query Read { viewer { login } } mutation Write($i: AddCommentInput!) { addComment(input: $i) { clientMutationId } }", "-f", "operationName=Read"])

    def test_a_clear_read_passes_as_it_was_typed_and_is_not_logged_as_a_comment(self):
        op_file = self.body("Read")
        for args in (*self.READS,
                     ["--hostname=github.com", "api", "graphql", "-f", "query=query Read { viewer { login } }", "-F", "operationName=@" + op_file],
                     ["--hostname=github.com", "api", "graphql", "-f", "query=query Read { viewer { login } } mutation Write($i: AddCommentInput!) { addComment(input: $i) { clientMutationId } }", "-F", "operationName=@" + op_file]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)
        self.assertEqual(self.policy_log(), [])

    def test_the_rewrite_and_budget_layers_leave_it_alone(self):
        """gh_rewrite adds `--cache 15s` to an `api` read and gh_budget looks for its --hostname, both only when `api` comes first. The first call shows the rewrite is on."""
        d = self.home / ".config" / "gh-wrapper"
        (d / "budget").write_text("on\n")
        self.assertIn("--cache", self.api_calls(["api", "user"])[-1])
        for args in self.READS:
            with self.subTest(args):
                self.assertEqual(self.api_calls(args), [args])

    def api_calls(self, args):
        """What reached gh, without the budget layer's own `api rate_limit` read."""
        done = self.run_gh(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return [c["argv"] for c in self.real_calls() if c["argv"][:2] != ["api", "rate_limit"]]

    def test_a_call_that_may_post_or_cannot_be_read_is_refused(self):
        body = self.doc({"body": BARE})
        for lead in (["-X", "GET"], ["--hostname", "github.com"]):
            for more in (["-X", "POST"], ["--method=PATCH"], ["--input", body], ["--frobnicate"], ["-X"], ["extra"]):
                with self.subTest(lead=lead, more=more):
                    self.refused(self.run_gh(*lead, "api", ISSUE_COMMENTS, *more), "method and path cannot be told", "Put `api` right after `gh`")
        for more in (["-f", "body=" + BARE], ["-F", "body=@" + self.body(BARE)]):
            with self.subTest(more=more):
                self.refused(self.run_gh("--hostname", "github.com", "api", ISSUE_COMMENTS, *more), "method and path cannot be told", "Put `api` right after `gh`")
        for args in (["-X", "POST", "api", "user"], ["-f", "body=" + BARE, "api", ISSUE_COMMENTS], ["--input", body, "api", ISSUE_COMMENTS], ["--frobnicate", "x", "api", "user"],
                     ["--frobnicate=x", "api", "user"], ["-X", "GET", "--frobnicate", "x", "api", "user"], ["-X", "api", "api", "user"], ["-X", "GET", "api"],
                     ["--hostname", "github.com", "api", "graphql", "-f", "query=" + mutation("addComment")],
                     ["--hostname=github.com", "api", "graphql", "-f", 'query=query Read { search(query:"#123", type:ISSUE) { issueCount } } mutation Write($i:AddCommentInput!) { addComment(input:$i) { clientMutationId } }', "-f", "operationName=Write", "-f", "input[body]=" + BARE],
                     ["--hostname=github.com", "api", "graphql", "-f", "query=# post\rmutation Write($i:AddCommentInput!) { addComment(input:$i) { clientMutationId } }", "-f", "input[body]=" + BARE],
                     ["--hostname", "github.com", "api", "graphql?query=mutation", "-f", "query={ viewer { login } }"],
                     ["--hostname", "github.com", "api", "graphql", "-f", "query=   "],
                     ["-X", "GET", "api", "/GraphQL?query=x"]):
            with self.subTest(args):
                self.refused(self.run_gh(*args), "method and path cannot be told", "Put `api` right after `gh`")
                self.assertEqual(self.last(), ("agent-header", "refused", "unreadable-call", True))

    def test_help_switched_off_again_is_a_post_and_help_still_passes(self):
        """gh keeps the last help value, so `gh --help --help=false api ...` runs the call."""
        post = ["api", ISSUE_COMMENTS, "-f", "body=" + BARE]
        for off in (["--help", "--help=false"], ["--help", "-h=false"], ["-h", "--help=false"], ["--help", "--help", "--help=0"], ["--help=true", "--help=false"],
                    ["-X", "POST", "--help", "--help=false"], ["--help", "-X", "POST", "--help=false"]):
            with self.subTest(off):
                self.refused(self.run_gh(*off, *post), "method and path cannot be told")
        self.refused(self.run_gh("--help", *post, "--help=false"), "method and path cannot be told")
        for args in (["--help"], ["api", "--help"], ["pr", "comment", "--help"], ["--help", "api"], ["--help", *post], ["--help=false", "--help", *post],
                     ["--help", "--help=false", "api", "user"]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)


class CommandWords(Comments):
    """What stands before a command word decides which word gh takes for the command. A call whose command cannot be told is refused when its words name a covered one."""
    UNTOLD = (("pr comment", ["pr", "--body", "ready", "comment", "5"]), ("issue comment", ["issue", "--body", "list", "comment", "5"]), ("pr comment", ["pr", "", "comment", "--body", BARE]),
              ("pr comment", ["pr", "-", "comment", "--body", BARE]), ("pr review", ["pr", "-b", "view", "review", "5", "--comment"]), ("pr comment", ["--body", "ready", "pr", "comment", "5"]),
              ("issue reopen", ["--comment", "list", "issue", "-c", "view", "reopen", "5"]))

    def test_a_covered_command_that_cannot_be_told_is_refused_and_logged(self):
        for command, args in self.UNTOLD:
            with self.subTest(args):
                self.refused(self.run_gh(*args), "the command words do not come first", "Put `%s` right after `gh` and the flags after it" % command)
                self.assertEqual(self.last(), ("agent-header", "refused", "unreadable-call", True))
                self.passed(self.run_gh(*args, env={}), args)
                self.assertEqual(self.last(), ("agent-header", "allowed", "no-marker", False))
        self.refused(self.run_gh("", "pr", "comment", "--body", BARE), "Put `pr comment` right after `gh`")      # gh skips an empty word before the group too

    def test_a_work_rule_judges_the_same_calls(self):
        for args in (["pr", "--body", "ready", "merge", "5", "--merge"], ["pr", "", "merge", "--merge"], ["", "pr", "merge", "--merge"]):
            with self.subTest(args):
                self.refused(self.run_gh(*args, env={}), "whether it follows the rules cannot be told", "Put `pr merge` right after `gh`")

    def test_a_command_that_can_be_told_passes_whatever_words_its_values_hold(self):
        for args in (["pr", "-R", "o/r", "view", "5"], ["-R", "o/r", "pr", "view", "5"], ["-R", "o/r", "pr", "list", "--search", "comment"], ["pr", "list", "--search", "comment"],
                     ["issue", "-R", "o/r", "list", "-S", "comment"], ["pr", "view", "5", "--json", "comments"], ["pr", "--help", "comment", "5"], ["search", "--limit", "5", "prs", "pr", "comment"]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)
        self.assertEqual(self.policy_log(), [])
        for args in (["pr", "-R", "o/r", "comment", "5"], ["-R", "o/r", "pr", "--repo=o/r", "comment", "5"], ["pr", "--help=false", "comment", "5"]):
            with self.subTest(args):
                self.passed(self.run_gh(*args, "--body", GOOD), [*args, "--body", GOOD])
                self.refused(self.run_gh(*args, "--body", BARE), "does not start with the agent-written header")

    def test_a_short_switch_takes_a_value_as_its_long_form_does(self):
        for args in (["pr", "review", "5", "-a=true"], ["pr", "review", "5", "--approve=true"], ["api", "-i=true", "user"], ["pr", "comment", "5", "-w=false", "--body", GOOD]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)
        said = [self.run_gh("pr", "review", "5", flag) for flag in ("-a=false", "--approve=false")]
        for done in said:
            self.refused(done, "it has no text")
        self.assertEqual(said[0].stderr, said[1].stderr)
        self.refused(self.run_gh("pr", "comment", "5", "-w=true", "--body", GOOD), "typed in an editor or the browser")


class GraphQL(Comments):
    def graphql(self, query, *more):
        return ["api", "graphql", "-f", "query=" + query, *more]

    def test_every_comment_mutation_is_judged_inline_and_through_its_variables(self):
        for name, says in (("addComment", TOOL), ("updateIssueComment", HAND), ("addPullRequestReviewComment", TOOL), ("addPullRequestReviewThread", TOOL),
                           ("addPullRequestReviewThreadReply", TOOL), ("updatePullRequestReviewComment", HAND), ("updatePullRequestReview", HAND),
                           ("addPullRequestReview", HAND), ("submitPullRequestReview", HAND)):
            whole = "mutation($input: X!) { %s(input: $input) { clientMutationId } }" % name
            for make in (lambda t: self.graphql(mutation(name, "body: %s" % json.dumps(t))),
                         lambda t: self.graphql(mutation(name, "body: $b"), "-f", "b=" + t),
                         lambda t: self.graphql(mutation(name, "body: $b"), "-F", "b=@" + self.body(t)),
                         lambda t: self.graphql(whole, "-f", "input[subjectId]=I", "-F", "input[body]=@" + self.body(t)),
                         lambda t: ["api", "graphql", "--input", self.doc({"query": whole, "variables": {"input": {"body": t}}})],
                         lambda t: ["api", "https://api.github.com/graphql", "--input", self.doc({"query": mutation(name, "body: $b"), "variables": {"b": t}})]):
                with self.subTest(name=name, args=make("T")):
                    self.refused(self.run_gh(*make(BARE)), says)
                    self.assertEqual(self.run_gh(*make(GOOD)).returncode, 0)
                    self.assertEqual(len(self.real_calls()), 1)

    def test_reads_and_mutations_that_send_no_comment_pass(self):
        for query in ("{ viewer { login } }", "query mutation { viewer { login } }", 'query { search(query: "mutation addComment") { issueCount } }',
                      "# a mutation\nquery { viewer { login } }", 'mutation { resolveReviewThread(input: {threadId: "T"}) { thread { isResolved } } }',
                      'mutation { deleteIssueComment(input: {id: "C"}) { clientMutationId } }',
                      'mutation { addPullRequestReview(input: {pullRequestId: "P", event: APPROVE}) { clientMutationId } }'):
            with self.subTest(query):
                args = self.graphql(query)
                self.passed(self.run_gh(*args), args)
        self.assertEqual(self.policy_log(), [])

    def test_a_query_file_is_read_and_an_operation_that_cannot_be_told_is_refused(self):
        args = ["api", "graphql", "-F", "query=@" + self.body("query { viewer { login } }")]
        self.passed(self.run_gh(*args), args)
        self.refused(self.run_gh("api", "graphql", "-F", "query=@" + self.body(mutation("addComment", 'body: "x"'))), TOOL)
        for args in (["-F", "query=@-"], ["--input", "-"], ["-F", "n=5"], self.graphql("fragment F on Mutation { addComment(input: $i) { id } } mutation { ...F }")[2:],
                     self.graphql("mutation { addComment(input: {body: ")[2:]):
            with self.subTest(args):
                self.refused(self.run_gh("api", "graphql", *args, stdin="{}"), "GraphQL operation cannot be told")
                self.assertEqual(self.last(), ("agent-header", "refused", "unreadable-call", True))

    def test_text_the_query_does_not_show_is_refused(self):
        for args in (self.graphql(mutation("addComment", "body: $b")), self.graphql(mutation("addComment", 'body: """%s"""' % GOOD)),
                     self.graphql(mutation("addComment", args="")), self.graphql("mutation { addComment { id } }")):
            with self.subTest(args):
                self.refused(self.run_gh(*args), "-F body=@FILE")

    def test_a_variable_is_read_from_where_gh_puts_it(self):
        """For the endpoint `graphql` gh puts every field but query and operationName under `variables`, so `variables[body]` is part of a variable named `variables`.
        For any other spelling of the endpoint, and in an --input file, `variables` is the object that holds them."""
        two = "mutation($body: String!, $variables: X!) { a: addComment(input: {subjectId: \"I\", body: $body}) { id } b: addComment(input: $variables) { id } }"
        for body, inner in ((BARE, GOOD), (GOOD, BARE)):
            with self.subTest(body=body):
                self.refused(self.run_gh(*self.graphql(two, "-f", "body=" + body, "-F", "variables[body]=@" + self.body(inner), "-f", "variables[subjectId]=I")), TOOL)
        args = self.graphql(two, "-f", "body=" + GOOD, "-f", "variables[body]=" + GOOD)
        self.passed(self.run_gh(*args), args)
        one = mutation("addComment", "body: $body")
        self.refused(self.run_gh(*self.graphql(one, "-f", "body=" + BARE, "-f", "variables[body]=" + GOOD)), TOOL)
        for endpoint in ("/graphql", "graphql?x=1", "https://api.github.com/graphql", "GraphQL"):
            with self.subTest(endpoint):
                for more in (["-f", "variables[body]=" + BARE], ["-f", "body=" + GOOD], ["-f", "body=" + GOOD, "-f", "variables[body]=" + BARE]):
                    self.refused(self.run_gh("api", endpoint, "-f", "query=" + one, *more))
        args = ["api", "/graphql", "-f", "query=" + one, "-f", "variables[body]=" + GOOD]
        self.passed(self.run_gh(*args), args)
        self.refused(self.run_gh(*self.graphql(mutation("addComment", "body: $operationName"), "-f", "operationName=" + GOOD)), TOOL)      # gh sends it, but not as a variable

    def test_a_mutation_given_in_more_than_one_place_is_refused_and_a_read_is_not(self):
        one = mutation("addComment", "body: $body")
        good = self.doc({"query": one, "variables": {"body": GOOD}})
        self.assertEqual(self.run_gh("api", "graphql", "--input", good).returncode, 0)
        for args in (["graphql", "--input", good, "-f", "body=" + GOOD], ["graphql", "--input", good, "--input", good], ["graphql?body=x", "-f", "query=" + one, "-f", "variables[body]=" + GOOD]):
            with self.subTest(args):
                self.refused(self.run_gh("api", *args), "more than one place")
        args = ["api", "graphql?x=1", "-f", "query={ viewer { login } }"]
        self.passed(self.run_gh(*args), args)

    def test_a_name_given_twice_in_a_mutation_is_refused(self):
        for given in ("input: {body: %s, body: %s}", "input: {body: %s}, input: {body: %s}"):
            for texts in ((BARE, GOOD), (GOOD, BARE)):
                with self.subTest(given=given, texts=texts):
                    query = "mutation { addComment(%s) { id } }" % (given % tuple(json.dumps(t) for t in texts))
                    self.refused(self.run_gh(*self.graphql(query)), "GraphQL operation cannot be told")

    def test_every_mutation_of_a_document_counts(self):
        query = 'mutation A { a: resolveReviewThread(input: {threadId: "T"}) @include(if: true) { thread { id } } b: addComment(input: {subjectId: "I", body: "%s"}) { id } }' % "bare"
        self.refused(self.run_gh(*self.graphql(query)))
        self.refused(self.run_gh(*self.graphql("query Q($a: [ID!] = [1]) { viewer { login } } " + mutation("addComment", 'body: "bare"'))))

    def test_a_query_next_to_a_comment_mutation_passes_when_operation_name_selects_the_query_and_refuses_otherwise(self):
        read, says = "query Read { viewer { login } } ", "send the query in its own call, without the mutation"
        named_write = "mutation Write($i: AddCommentInput!) { addComment(input: $i) { clientMutationId } }"
        args = self.graphql(read + named_write, "-f", "operationName=Read")
        self.passed(self.run_gh(*args), args)
        doc_path = self.doc({"query": read + named_write, "operationName": "Read"})
        self.assertEqual(self.run_gh("api", "graphql", "--input", doc_path).returncode, 0)
        for extra_args in (
            self.graphql(read + mutation("addComment", 'body: "bare"'), "-f", "operationName=Read"),
            self.graphql(mutation("addComment", 'body: "bare"') + " { viewer { login } }", "-f", "operationName=Read"),
            self.graphql(read + named_write),
            self.graphql(read + named_write, "-f", "operationName=Write"),
            self.graphql(read + "mutation Read($i: AddCommentInput!) { addComment(input: $i) { clientMutationId } }", "-f", "operationName=Read"),
        ):
            with self.subTest(extra_args):
                self.refused(self.run_gh(*extra_args), says)
        self.assertNotIn(says, self.run_gh(*self.graphql(mutation("addComment", 'body: "bare"'))).stderr)
        for args in (self.graphql(read), self.graphql(read + mutation("addComment", "body: $b"), "-f", "b=" + GOOD)):
            with self.subTest(args):
                self.passed(self.run_gh(*args), args)

    def test_a_graphql_comment_or_review_is_checked_for_private_words_and_private_nodes_pass(self):
        self.checker((ROOT / "dot_local/bin/executable_public-text-check").read_text())
        classes, terms = self.body(public_text_table.render()), self.body("host name\tzebra-host\n")
        env = dict(AGENT, PUBLIC_TEXT_CLASSES_FILE=classes, PUBLIC_TEXT_TERMS_FILE=terms)
        secret = GOOD.replace("the last push", "zebra-host")
        pub = self.graphql(mutation("addComment", args='subjectId: "NODE_PUBLIC", body: $b'), "-f", "b=" + secret)
        priv = self.graphql(mutation("addComment", args='subjectId: "NODE_PRIVATE", body: $b'), "-f", "b=" + secret)
        unknown = self.graphql(mutation("addComment", args='subjectId: "NODE_UNKNOWN", body: $b'), "-f", "b=" + secret)
        unknown_clean = self.graphql(mutation("addComment", args='subjectId: "NODE_UNKNOWN", body: $b'), "-f", "b=" + GOOD)
        done = self.run_gh(*pub, env=env)
        self.refused(done, "its text was not passed", "for o/r", "host name")
        self.assertNotIn("zebra", done.stderr)
        self.passed(self.run_gh(*priv, env=env), priv)
        self.refused(self.run_gh(*unknown, env=env), "host name")      # unreadable node fails closed (checked as public)
        self.passed(self.run_gh(*unknown_clean, env=env), unknown_clean)
        self.passed(self.run_gh(*pub, env=dict(env, PUBLIC_TEXT_SKIP="made-up")), pub, allow_warn=True)
        # Inline review comments and threads in addPullRequestReview: literal list, single-object coercion, and repeated -f array fields.
        review_q = 'mutation($b: String!, $c: String!) { addPullRequestReview(input: {pullRequestId: "NODE_PUBLIC", event: COMMENT, body: $b, comments: [{path: "a.py", position: 1, body: $c}]}) { clientMutationId } }'
        self.refused(self.run_gh(*self.graphql(review_q, "-f", "b=" + GOOD, "-f", "c=On zebra-host."), env=env), "host name")
        self.passed(self.run_gh(*self.graphql(review_q, "-f", "b=" + GOOD, "-f", "c=Clean note."), env=env), self.graphql(review_q, "-f", "b=" + GOOD, "-f", "c=Clean note."))
        single_q = 'mutation($b: String!, $c: String!) { addPullRequestReview(input: {pullRequestId: "NODE_PUBLIC", event: COMMENT, body: $b, threads: {path: "a.py", line: 1, body: $c}}) { clientMutationId } }'
        self.refused(self.run_gh(*self.graphql(single_q, "-f", "b=" + GOOD, "-f", "c=On zebra-host."), env=env), "host name")
        multi_q = 'mutation($input: AddPullRequestReviewInput!) { addPullRequestReview(input: $input) { clientMutationId } }'
        self.refused(self.run_gh(*self.graphql(multi_q, "-f", "input[pullRequestId]=NODE_PUBLIC", "-f", "input[event]=COMMENT", "-f", "input[body]=" + GOOD,
                                               "-f", "input[threads][][body]=On zebra-host.", "-f", "input[threads][][body]=Clean second."), env=env), "host name")
        # Inline -F placeholder in a GraphQL text variable or in -F query='...' is refused, while read queries and non-comment mutations pass.
        self.refused(self.run_gh(*self.graphql(mutation("addComment", args='subjectId: "NODE_PUBLIC", body: $b'), "-F", "b=" + GOOD + " {branch}"), env=env), "placeholder")
        self.refused(self.run_gh(*self.graphql(mutation("addComment", args='subjectId: "NODE_PUBLIC", body: $b'), "-F", "b=" + GOOD + " :repo"), env=env), "placeholder")
        self.refused(self.run_gh("api", "graphql", "-F", "query=" + mutation("addComment", args='subjectId: "NODE_PUBLIC", body: %s' % json.dumps(GOOD + " :repo")), env=env), "placeholder")
        self.refused(self.run_gh("api", "graphql", "-F", 'query=mutation { addDiscussionComment(input: {discussionId: "NODE_PUBLIC", body: "Project {repo}"}) { clientMutationId } }', env=env), "placeholder")
        read_ph = self.graphql("query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { name } }", "-F", "owner={owner}", "-F", "name={repo}")
        self.passed(self.run_gh(*read_ph, env=env), read_ph)
        non_comment_mut = self.graphql('mutation($t: ID!) { resolveReviewThread(input: {threadId: $t}) { thread { isResolved } } }', "-F", "t={repo}")
        self.passed(self.run_gh(*non_comment_mut, env=env), non_comment_mut)
        # Discussion comments and edits (commentId + discussion.repository) are checked for private words.
        disc_pub = self.graphql('mutation { addDiscussionComment(input: {discussionId: "NODE_PUBLIC", body: "On zebra-host."}) { clientMutationId } }')
        disc_priv = self.graphql('mutation { addDiscussionComment(input: {discussionId: "NODE_PRIVATE", body: "On zebra-host."}) { clientMutationId } }')
        disc_edit_priv = self.graphql('mutation { updateDiscussionComment(input: {commentId: "DC_PRIVATE", body: "On zebra-host."}) { clientMutationId } }')
        disc_edit_pub = self.graphql('mutation { updateDiscussionComment(input: {commentId: "DC_PUBLIC", body: "On zebra-host."}) { clientMutationId } }')
        disc_clean = self.graphql('mutation { addDiscussionComment(input: {discussionId: "NODE_PUBLIC", body: "Clean discussion reply."}) { clientMutationId } }')
        self.refused(self.run_gh(*disc_pub, env=env), "host name")
        self.refused(self.run_gh(*disc_edit_pub, env=env), "host name")
        self.passed(self.run_gh(*disc_priv, env=env), disc_priv)
        self.passed(self.run_gh(*disc_edit_priv, env=env), disc_edit_priv)
        self.passed(self.run_gh(*disc_clean, env=env), disc_clean)
        self.assertNotIn("zebra", json.dumps(self.policy_log()))

    def test_the_mutation_reader_agrees_with_the_bash_hooks(self):
        """gh_surface.mutation_fields reads the same documents for the Bash hook. Two readers, since each is installed without the other, so one table holds them together."""
        sys.path.insert(0, str(ROOT / "dot_local/share/agent-harness/hooks"))
        self.addCleanup(sys.path.remove, str(ROOT / "dot_local/share/agent-harness/hooks"))
        from gh_surface import GRAPHQL as TABLE, mutation_fields
        for query in ("{ a }", "query Q { a(x: 1) { b } }", mutation("addComment"), "mutation M($a: [ID!]! = [\"x\"], $b: I = {c: 1}) @d(e: 1) { a(input: $a) { b } c d: e @f { g } }",
                      "mutation { ...F }", "mutation { a", 'mutation { a(b: "}{ mutation") { c } }', "subscription { a } mutation { b }", "fragment F on X { a } mutation { b }"):
            with self.subTest(query):
                try:
                    ours = [name for name, _ in K.Reader(query).mutation_fields()]
                except ValueError:
                    ours = None
                self.assertEqual(ours, mutation_fields(query))
        comments = {name for name, row in TABLE.items() if "comment" in {str(e).lower() for e in row[0]}}
        self.assertTrue(comments)
        self.assertLessEqual(comments, set(K.MUTATIONS))


class Marker(Comments):
    def test_each_harness_marker_makes_the_call_an_agents_and_no_marker_or_an_empty_one_does_not(self):
        self.assertEqual(HARNESS_MARKERS, ("CLAUDECODE", "CODEX_THREAD_ID", "CURSOR_AGENT", "PI_CODING_AGENT", "ANTIGRAVITY_AGENT"))
        args = ["pr", "comment", "5", "--body", BARE]
        for name in HARNESS_MARKERS:
            with self.subTest(name):
                self.refused(self.run_gh(*args, env={name: "x"}))
                self.passed(self.run_gh(*args, env={name: ""}), args)
        self.passed(self.run_gh(*args, env={}), args)
        self.passed(self.run_gh(*args, env={"T3CODE_THREAD_ID": "t", "AI_AGENT": "1"}), args)

    def test_a_terminal_changes_nothing(self):
        env = self.env
        self.env = lambda extra=None: env({**(extra or {}), **AGENT})
        self.addCleanup(setattr, self, "env", env)
        done = self.gh_tty("pr", "comment", "5", "--body", BARE, cwd=self.other_cwd)
        self.assertEqual((done.returncode, self.real_calls()), (1, []), done.stderr)

    def test_no_caller_name_excuses_text_without_the_header(self):
        self.refused(self.run_gh("api", ISSUE_COMMENTS, "-f", "body=" + BARE, env={**AGENT, "GH_CALLER": "pr-thread-reply", "GH_URGENT": "1"}))


class Header(unittest.TestCase):
    def test_the_form_pr_thread_reply_writes_and_nothing_less(self):
        note, line = "> [!NOTE]\n", "> 🤖 Agent-assisted reply for @%s\n"
        for login in ("octo-login", "a", "my.app[bot]", "x_y"):
            self.assertTrue(H.starts_with_header(note + line % login + "\ntext"), login)
        for text in (GOOD.replace("\n", "\r\n"), HEAD, HEAD.rstrip("\n"), H.HEADER % "me" + "\n\ntext"):
            self.assertTrue(H.starts_with_header(text), repr(text))
        for text in ("", "text\n\n" + HEAD, "\n" + GOOD, " " + GOOD, note + "\ntext", line % "a" + "\ntext", note + line % "" + "\ntext", note + line % "a b" + "\ntext",
                     note + line % "a" + "text", note.lower() + line % "a" + "\ntext", GOOD.replace("🤖 ", ""), GOOD.replace("reply", "note")):
            self.assertFalse(H.starts_with_header(text), repr(text))

    def test_a_note_gets_the_header_only_for_an_agent_and_only_then_asks_for_the_login(self):
        self.assertEqual(H.note("text", {}, login=lambda: self.fail("asked for the login")), "text")
        noted = H.note("text", AGENT, login=lambda: "me")
        self.assertEqual(noted, "> [!NOTE]\n> 🤖 Agent-assisted reply for @me\n\ntext")
        self.assertTrue(H.starts_with_header(noted))


class Faults(Comments):
    """A check that breaks never stops gh, never opens the older rules, and says so once on standard error and once in policy.jsonl."""
    BREAKS = {"an exception": ("gh_comment_check.py", "def before(call, rule):\n    raise RuntimeError('broken SECRETWORD')\n", "RuntimeError"),
              "a file that does not parse": ("gh_comment_check.py", "def before(:\n", "SyntaxError"), "a missing file": ("gh_comment_check.py", None, "ModuleNotFoundError"),
              "a missing header file": ("gh_agent_header.py", None, "ModuleNotFoundError"),
              "an entry layer that does not parse": ("gh_comment.py", "def before(:\n", "SyntaxError"), "a missing entry layer": ("gh_comment.py", None, "ModuleNotFoundError")}

    def broken(self, what):
        name, source, error = self.BREAKS[what]
        path = self.tmp / "lib" / name
        whole = path.read_text()
        self.addCleanup(path.write_text, whole)
        path.unlink() if source is None else path.write_text(source)
        return lambda: path.write_text(whole), error

    def test_ordinary_calls_still_run_with_one_warning_line_and_one_log_line(self):
        for what in self.BREAKS:
            restore, error = self.broken(what)
            for args in (["pr", "comment", "5", "--body", BARE], ["pr", "list"], ["api", "rate_limit"], ["pr", "merge", "5", "--squash"]):
                with self.subTest(what=what, args=args):
                    before = len(self.policy_log())
                    done = self.run_gh(*args)
                    self.assertEqual((done.returncode, done.stdout), (0, "real gh out\n"), done.stderr)
                    self.assertEqual([c["argv"] for c in self.real_calls()], [args])
                    warned = [l for l in done.stderr.splitlines() if l != "real gh err"]
                    self.assertEqual(len(warned), 1, warned)
                    self.assertRegex(warned[0], r"^gh-wrapper: layer gh_comment failed \(%s: .*\); the call goes on$" % error)
                    new = self.policy_log()[before:]
                    self.assertEqual([(r["rule"], r["outcome"], r["reason"], r["marker"]) for r in new],
                                     [("agent-header", "failed", error, True)])
                    self.assertNotIn("SECRETWORD", json.dumps(new))
            restore()

    def test_the_older_rules_still_refuse(self):
        for what in self.BREAKS:
            restore, _ = self.broken(what)
            for args, says in ((["issue", "close", "5", "--comment", BARE], "an issue closes only with a merged pull request"), (["pr", "merge", "5", "--merge"], "merges are squash only"),
                               (["issue", "create", "--title", "t", "--body", "bare"], "the issue body has no"), (["pr", "create", "--title", "t", "--body", "x"], "not linked to an issue")):
                with self.subTest(what=what, args=args):
                    done = self.run_gh(*args)
                    self.assertEqual(done.returncode, 1, done.stderr)
                    self.assertIn(says, done.stderr)
                    self.assertEqual([c["argv"] for c in self.real_calls() if c["argv"][1] != "view"], [])
            restore()

    def test_a_log_that_cannot_be_written_changes_no_answer(self):
        state = self.home / ".local" / "state"
        state.mkdir(parents=True)
        (state / "gh-wrapper").write_text("a file where the folder goes")
        self.refused(self.run_gh("pr", "comment", "5", "--body", BARE))
        self.assertEqual(self.run_gh("pr", "comment", "5", "--body", GOOD).returncode, 0)


class Switch(Comments):
    def test_with_the_policy_off_or_missing_as_on_the_work_profile_nothing_is_refused_said_or_logged(self):
        calls = (["pr", "comment", "5", "--body", BARE], ["issue", "comment", "5", "--body-file", "-"], ["pr", "review", "5", "--comment", "--body", BARE],
                 ["pr", "close", "5", "--comment", BARE], ["issue", "close", "5", "--comment", BARE], ["api", ISSUE_COMMENTS, "-f", "body=" + BARE],
                 ["api", "graphql", "--input", "-"], ["-X", "POST", "api", ISSUE_COMMENTS])
        sent = '{"query": "{ viewer { login } }"}'
        for setting in ("off", None):
            self.switch("off") if setting else (self.home / ".config" / "gh-wrapper" / "policy").unlink()
            for budget in ("off", "on"):
                (self.home / ".config" / "gh-wrapper" / "budget").write_text(budget + "\n")
                for args in calls:
                    with self.subTest(setting=setting, budget=budget, args=args):
                        done = self.run_gh(*args, env={**AGENT, "GH_URGENT": "1"}, stdin=sent)
                        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "real gh out\n", "real gh err\n"))
                        self.assertEqual([(c["argv"], c["stdin"]) for c in self.real_calls()], [(args, sent)])
        for name in ("gh_comment.py", "gh_comment_check.py"):      # nor does a lost file say anything there
            (self.tmp / "lib" / name).unlink()
            self.passed(self.run_gh(*calls[0], env=AGENT), calls[0])
        self.assertEqual(self.policy_log(), [])

    def test_with_the_policy_off_a_short_switch_with_a_value_changes_no_call(self):
        self.switch("off")
        (self.home / ".config" / "gh-wrapper" / "budget").write_text("on\n")
        self.passed(self.run_gh("api", "-i=true", "user", env=AGENT), ["api", "-i=true", "user"])


class Log(Comments):
    def test_every_covered_call_is_one_line_with_its_outcome_reason_and_marker_and_never_the_text(self):
        path = self.body(BARE)
        for args, env, want in ((["pr", "comment", "5", "--body", BARE], AGENT, [("agent-header", "refused", "no-header", True)]),
                                (["pr", "comment", "5", "--body", GOOD], AGENT, [("agent-header", "allowed", "header", True), ("private-words", "allowed", "read", True)]),
                                (["pr", "comment", "5", "--body", BARE], {}, [("agent-header", "allowed", "no-marker", False)]),
                                (["pr", "comment", "5", "--body", GOOD], {}, [("agent-header", "allowed", "header", False)]),
                                (["pr", "comment", "5", "-F", "-"], AGENT, [("agent-header", "refused", "unreadable-text", True)]),
                                (["pr", "comment", "5", "-F", "-"], {}, [("agent-header", "allowed", "no-marker", False)]),
                                (["api", "graphql", "-F", "query=@-"], AGENT, [("agent-header", "refused", "unreadable-call", True)]),
                                (["pr", "close", "5", "-c", BARE], AGENT, [("agent-header", "refused", "no-header", True)]),
                                (["api", ISSUE_COMMENTS, "-F", "body=@" + path], AGENT, [("agent-header", "refused", "no-header", True)])):
            with self.subTest(args=args, env=env):
                before = len(self.policy_log())
                self.run_gh(*args, env=dict(env, GH_CALLER="who-test"))
                rows = self.policy_log()[before:]
                self.assertEqual([(line["rule"], line["outcome"], line["reason"], line["marker"]) for line in rows], want)
                for line in rows:
                    self.assertEqual((line["who"], line["kind"], line["pr"]), ("who-test", None, None))
                    self.assertRegex(line["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                    self.assertEqual(set(line), {"utc", "rule", "outcome", "class", "kind", "pr", "who", "reason", "marker"})
        text = (self.home / ".local/state/gh-wrapper/policy.jsonl").read_text()
        for private in ("SECRETWORD", "Fixed in", "octo-login", str(self.files)):
            self.assertNotIn(private, text)


if __name__ == "__main__":
    unittest.main()
