"""The work rules of the gh wrapper (scripts/gh-wrapper-lib/gh_policy.py): issue first, squash only, the issue form, the close rule.

Each test drives the installed layout (bin/gh next to lib/) as a caller does, with a fake real gh that answers the issue and pull request reads from the
environment and records every call. A refusal is a non-zero exit with the sentence on standard error and no write reaching the real gh.
"""
import json
import os
import stat
import subprocess
import sys
import unittest

from test_gh_wrapper import LIB, WrapperBase, load_wrapper

sys.path.insert(0, str(LIB))
import gh_policy as P      # noqa: E402
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

W = load_wrapper()

ISSUE = "https://github.com/someone/other/issues/%d"
PULL = "https://github.com/someone/other/pull/%d"

FAKE_GH = '''#!%s
import json, os, sys
a = sys.argv[1:]
with open(os.path.join(os.environ["FAKE"], "gh-calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": a, "prompt_disabled": os.environ.get("GH_PROMPT_DISABLED")}) + "\\n")
def say(doc):
    print(json.dumps(doc)); sys.exit(0)
def fail():
    sys.stderr.write("GraphQL: Could not resolve to an issue or pull request\\n"); sys.exit(1)
if "--json" in a and a[:2] in (["issue", "view"], ["pr", "view"]):
    raw = json.loads(os.environ.get("FAKE_RAW", "{}"))
    if a[a.index("--json") + 1] in raw:
        print(raw[a[a.index("--json") + 1]]); sys.exit(0)
if a[:2] == ["issue", "view"] and "--json" in a:
    n, fields = a[2], a[a.index("--json") + 1]
    issues = json.loads(os.environ.get("FAKE_ISSUES", "{}"))
    if n not in issues:
        fail()
    if fields == "state,url":
        say(issues[n])
    if fields == "number,url":
        say({"number": issues[n].get("number", int(n.rsplit("/", 1)[-1])), "url": issues[n]["url"]})
    say({"closedByPullRequestsReferences": [{"url": u} for u in json.loads(os.environ.get("FAKE_CLOSED_BY", "{}")).get(n, [])]})
if a[:2] == ["pr", "view"] and "--json" in a and a[a.index("--json") + 1] == "state,title,body":
    prs = json.loads(os.environ.get("FAKE_PRS", "{}"))
    if a[2] not in prs:
        fail()
    say(prs[a[2]])
if a[:2] == ["pr", "view"] and "--json" in a:
    states = json.loads(os.environ.get("FAKE_PR_STATES", "{}"))
    if a[2] not in states:
        fail()
    say({"state": states[a[2]]})
print("real gh out")
''' % sys.executable

OPEN = {"5": {"state": "OPEN", "url": ISSUE % 5}}
GOOD_ISSUE = "## Problem\nIt is slow.\n\n## Wanted\nFast.\n\n## Done when\nIt is fast.\n"


class Policy(WrapperBase):
    def setUp(self):
        super().setUp()
        (self.realbin / "gh").write_text(FAKE_GH)
        self.switch("on")

    def switch(self, value):
        d = self.home / ".config" / "gh-wrapper"
        d.mkdir(parents=True, exist_ok=True)
        (d / "policy").write_text(value + "\n")

    def run_gh(self, *args, env=None):
        self.reset()
        return self.gh(*args, cwd=self.other_cwd, env=env)

    def writes(self):
        """The real gh calls that are not the layer's own reads."""
        return [c["argv"] for c in self.real_calls() if c["argv"][1:2] not in (["view"],)]

    def refused(self, done, sentence):
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(self.writes(), [], "a write reached the real gh")
        self.assertIn("gh-wrapper: refused", done.stderr)
        self.assertIn(sentence, done.stderr)

    def passed(self, done, *args):
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.writes(), [list(args)])

    def policy_log(self):
        path = self.home / ".local" / "state" / "gh-wrapper" / "policy.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def body(self, text):
        """A body file of its own for each call, so a table of cases can make several before any runs."""
        return self.file("body-%d.md" % len(list(self.files.iterdir())), text)

    # ---- the switch ---------------------------------------------------------------------------------------------------------------------------------

    @pruned
    def test_with_the_switch_off_or_missing_every_command_goes_through_as_before(self):
        for setting in ("off", None):
            with self.subTest(setting):
                if setting is None:
                    (self.home / ".config" / "gh-wrapper" / "policy").unlink()
                else:
                    self.switch(setting)
                for args in (["pr", "merge", "5", "--merge"], ["pr", "create", "--title", "t", "--body", "no link"], ["issue", "close", "5"],
                             ["issue", "create", "--title", "t", "--body", "bare"]):
                    done = self.run_gh(*args)
                    self.assertEqual((done.returncode, done.stdout), (0, "real gh out\n"), done.stderr)
                    self.assertEqual([c["argv"] for c in self.real_calls()], [args])

    def test_the_wrapper_hands_the_layer_the_flags_of_each_command_it_judges(self):
        for klass in P.RULE_OF:
            self.assertIn(klass, W.FOR_LAYERS)
            self.assertIn(W.FOR_LAYERS[klass], W.FLAGS)

    # ---- issue first --------------------------------------------------------------------------------------------------------------------------------

    @pruned
    def test_a_pull_request_with_no_linked_issue_is_refused_and_the_sentence_says_what_to_run(self):
        for args in (["--title", "t", "--body", "no link here"], ["--title", "t", "--body", "text\nCloses #5"], ["--title", "t", "--body", "closes #5"],
                     ["--title", "t", "--body-file", self.body("Closes #5 and more words\n")]):
            with self.subTest(args):
                done = self.run_gh("pr", "create", *args, env={"FAKE_ISSUES": json.dumps(OPEN)})
                self.refused(done, "first line of its body must be `Closes #N` or `Refs #N`")
                self.assertIn("issue-open", done.stderr)
                self.assertIn("pr-open", done.stderr)

    def test_a_pull_request_whose_body_cannot_be_read_is_refused(self):
        for args, why in ((["--title", "t"], "there is no body"), (["--title", "t", "--fill"], "there is no body"), (["--title", "t", "--body-file", "-"], "standard input"),
                          (["--title", "t", "--body-file", "/no/such/file"], "cannot be read")):
            with self.subTest(args):
                self.refused(self.run_gh("pr", "create", *args), why)

    @pruned
    def test_a_pull_request_linked_to_an_open_issue_goes_through_with_its_arguments_untouched(self):
        env = {"FAKE_ISSUES": json.dumps({**OPEN, "6": {"state": "OPEN", "url": ISSUE % 6}})}
        for first, n in (("Closes #5", "5"), ("Refs #6", "6")):
            with self.subTest(first):
                args = ["pr", "create", "--title", "t", "--body-file", self.body(first + "\n\nthe rest\n"), "--base", "main", "--draft"]
                done = self.run_gh(*args, env=env)
                self.passed(done, *args)
                read = [c for c in self.real_calls() if c["argv"][1:2] == ["view"]]
                self.assertEqual([c["argv"] for c in read], [["issue", "view", n, "--json", "state,url"]])
                self.assertEqual(read[0]["prompt_disabled"], "1")

    @pruned
    def test_the_issue_is_read_in_the_repository_the_command_names(self):
        done = self.run_gh("pr", "create", "--repo", "someone/other", "--title", "t", "--body", "Closes #5", env={"FAKE_ISSUES": json.dumps(OPEN)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.real_calls()[0]["argv"], ["issue", "view", "5", "-R", "someone/other", "--json", "state,url"])

    def test_the_link_must_name_an_open_issue_that_exists(self):
        for issues, why in (({"5": {"state": "CLOSED", "url": ISSUE % 5}}, "not an open issue"), ({"5": {"state": "OPEN", "url": PULL % 5}}, "not an open issue"),
                            ({}, "cannot be read")):
            with self.subTest(why, issues=issues):
                self.refused(self.run_gh("pr", "create", "--title", "t", "--body", "Closes #5", env={"FAKE_ISSUES": json.dumps(issues)}), why)

    def test_gh_pr_new_is_the_same_command_as_pr_create(self):
        self.refused(self.run_gh("pr", "new", "--title", "t", "--body", "no link"), "not linked to an issue")

    # The forms below are what each tool really sets (checked against the last 30 days of real pull requests when they were written).
    EXEMPT = (
        ("release", "release/v0.71.1", "release: prepare v0.71.1"),
        ("loop-engine pin bump", "loop-engine-v0.71.2", "feat(loop-engine): bump pins to 0.71.2"),
        ("loop-engine pin bump", "loop-engine-v0.71.2", "feat(loop-engine): import v0.71.2 skills; bump pins to 0.71.2"),  # the title before 2026-12-05
        ("t3 pin bump", "t3-pin/0.0.31", "t3 pin: 0.0.31"),
        ("revert", "revert-12-fix-the-thing", 'Revert "fix(area): the thing (#12)"'),
    )

    def test_exactly_the_release_pin_bump_and_revert_kinds_are_exempt(self):
        self.assertEqual(sorted({k for k, _, _ in self.EXEMPT}), sorted(k for k, _, _ in P.PR_WITHOUT_ISSUE))

    def test_each_exempt_kind_goes_through_with_no_issue_and_the_use_is_logged(self):
        for kind, head, title in self.EXEMPT:
            with self.subTest(kind, head=head):
                args = ["pr", "create", "--base", "main", "--head", head, "--title", title, "--body", "no link"]
                self.passed(self.run_gh(*args), *args)
                self.assertEqual([(r["rule"], r["outcome"], r["kind"]) for r in self.policy_log()][-1], ("issue-first", "exempt", kind))
                self.assertNotIn(head, json.dumps(self.policy_log()))

    def test_what_agent_kit_s_retired_version_scripts_made_is_refused_like_any_other(self):
        for head, title in (("agent-kit-v0.82.0", "chore(agent-kit): pin @cartwmic/agent-kit 0.82.0"), ("release/v0.76.3", "release: v0.76.3")):
            with self.subTest(head=head):
                self.refused(self.run_gh("pr", "create", "--head", head, "--title", title, "--body", "no link"), "not linked to an issue")

    @pruned
    def test_a_look_alike_made_by_hand_is_still_refused(self):
        for head, title, why in (("feature/x", "release: prepare v1.2.3", "the title alone"), ("release/v1.2.3", "add a thing", "the branch alone"),
                                 ("feature/x", 'Revert "something"', "a revert title on an ordinary branch"), ("revert-1-x", "undo it", "a revert branch with an ordinary title"),
                                 ("agent-kit-v1.2.3", "chore: bump", "the branch alone"), ("my-t3-pin/1", "t3 pin: 1", "a prefix"),
                                 ("release/v1.2", "release: prepare v1.2", "a version with two parts"), ("loop-engine-v1.2.3", "feat(loop-engine): other work", "the branch alone")):
            with self.subTest(why, head=head, title=title):
                self.refused(self.run_gh("pr", "create", "--head", head, "--title", title, "--body", "no link"), "not linked to an issue")

    @pruned
    def test_an_exempt_form_with_no_head_or_no_title_is_refused(self):
        self.refused(self.run_gh("pr", "create", "--title", "release: prepare v1.2.3", "--body", "no link"), "not linked to an issue")
        self.refused(self.run_gh("pr", "create", "--head", "release/v1.2.3", "--body", "no link"), "not linked to an issue")

    # ---- squash only --------------------------------------------------------------------------------------------------------------------------------

    @pruned
    def test_a_merge_commit_or_a_rebase_merge_is_refused_in_every_spelling(self):
        for flag, word in (("--merge", "--merge"), ("-m", "--merge"), ("--rebase", "--rebase"), ("-r", "--rebase")):
            with self.subTest(flag):
                done = self.run_gh("pr", "merge", "5", flag, "--match-head-commit", "abc")
                self.refused(done, "squash only: `%s` is refused. Merge with `--squash`." % word)
        self.refused(self.run_gh("pr", "-R", "someone/other", "merge", "5", "--merge"), "squash only")

    def test_a_squash_merge_through_the_gate_command_goes_through(self):
        for args in (["pr", "merge", "5", "--squash", "--match-head-commit", "abc123"], ["pr", "merge", "5", "-s", "--delete-branch", "--body-file", "-"],
                     ["pr", "merge", "5", "--auto", "--squash"], ["pr", "merge", "--help"]):
            with self.subTest(args):
                self.passed(self.run_gh(*args), *args)

    # gh reads a flag that stands before the group at the command, so a flag there must not switch the rules off: not a repository flag, not a `--name=value`.
    LEADING = (["-R", "x/y"], ["--repo", "x/y"], ["--repo=x/y"], ["-Rx/y"], ["-R=x/y"], ["-R", "x/y", "-R", "z/w"], ["--help=false"], ["--repo=x/y", "--help=false"],
               ["--reason=completed"], ["--merge=true"], ["--hostname", "github.com"], ["--no-such-flag"], ["-x", "value"])

    def test_a_flag_before_the_group_does_not_get_round_any_rule(self):
        body = self.body("no link")
        issue = self.body("## Problem\nx\n")
        for lead in self.LEADING:
            with self.subTest(lead):
                self.refused(self.run_gh(*lead, "pr", "merge", "5", "--merge"), "")
                self.refused(self.run_gh(*lead, "pr", "merge", "5", "--rebase"), "")
                self.refused(self.run_gh(*lead, "pr", "create", "--title", "t", "--body-file", body), "")
                self.refused(self.run_gh(*lead, "issue", "create", "--title", "t", "--body-file", issue), "")
                self.refused(self.run_gh(*lead, "issue", "close", "5"), "")

    def test_a_pull_request_or_issue_body_that_is_not_a_regular_file_is_refused(self):
        fifo = str(self.tmp / "body.fifo")
        os.mkfifo(fifo)      # what /dev/stdin and `<(...)` are: opening it here would block or leave gh an empty body
        for path in (fifo, "/dev/null"):
            with self.subTest(path):
                self.refused(self.run_gh("pr", "create", "--title", "t", "--body-file", path), "regular file")
                self.refused(self.run_gh("issue", "create", "--title", "t", "--body-file", path, "--label", "bug"), "regular file")

    @pruned
    def test_a_call_with_the_repository_flag_before_the_group_that_follows_the_rules_goes_through_and_reads_that_repository(self):
        env = {"FAKE_ISSUES": json.dumps(OPEN)}
        args = ["-R", "x/y", "pr", "create", "--title", "t", "--body", "Closes #5"]
        self.passed(self.run_gh(*args, env=env), *args)
        self.assertEqual(self.real_calls()[0]["argv"], ["issue", "view", "5", "-R", "x/y", "--json", "state,url"])
        for squash in (["--repo", "x/y", "pr", "merge", "5", "--squash"], ["--help=false", "pr", "merge", "5", "--squash"], ["-R", "x/y", "-R", "z/w", "pr", "merge", "5", "-s"]):
            self.passed(self.run_gh(*squash), *squash)

    @pruned
    def test_only_a_true_help_value_skips_the_rules(self):
        for flag in ("--help=false", "-h=false", "--help=0", "--help=false", "--help=nonsense"):
            with self.subTest(flag):
                self.refused(self.run_gh("pr", "merge", "5", "--merge", flag), "squash only")
        for lead in (["--help"], ["--help=true"], ["--repo=x/y", "--help"]):      # a help request before the group is still a help request
            with self.subTest(lead):
                args = [*lead, "pr", "merge", "5", "--merge"]
                self.passed(self.run_gh(*args), *args)
        for tail in (["--help"], ["-h"], ["--help=true"], ["--help=false", "--help"]):
            with self.subTest(tail):
                args = ["pr", "merge", "5", "--merge", *tail]
                self.passed(self.run_gh(*args), *args)

    def merge_script(self, caller_line):
        """A script named merge-pr.sh, as the coordinator's is, that runs the merge call."""
        script = self.tmp / "scripts" / "merge-pr.sh"
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/bin/sh\n%s\ngh pr merge 5 \"$@\" --match-head-commit abc\n" % caller_line)
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return str(script)

    def run_script(self, script, *flags, env=None):
        self.reset()
        return subprocess.run(["sh", script, *flags], cwd=str(self.other_cwd), capture_output=True, text=True, env=self.env(env), timeout=60)

    @pruned
    def test_no_caller_may_merge_with_a_merge_commit_or_a_rebase_the_coordinators_merge_script_included(self):
        named = self.merge_script("export GH_CALLER=merge-pr")      # what the coordinator's merge script sets, run as a script of that name
        for flag in ("--merge", "--rebase"):
            with self.subTest(flag):
                self.refused(self.run_script(named, flag), "`%s` is refused" % flag)
        self.refused(self.run_gh("pr", "merge", "5", "--merge", env={"GH_CALLER": "merge-pr"}), "`--merge` is refused")
        self.assertEqual([r["outcome"] for r in self.policy_log()], ["refused"] * 3)      # and no use of an exemption is logged
        done = self.run_script(named, "--squash")      # the merge call the coordinator's script makes now
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.writes(), [["pr", "merge", "5", "--squash", "--match-head-commit", "abc"]])

    # ---- the issue form -----------------------------------------------------------------------------------------------------------------------------

    def test_an_issue_needs_its_three_parts_and_exactly_one_kind_label(self):
        base = ["issue", "create", "--title", "t"]
        cases = (
            (["--body-file", self.body("## Problem\nx\n## Wanted\ny\n"), "--label", "bug"], "no Done when"),
            (["--body-file", self.body("Problem: x\n"), "--label", "bug"], "no Wanted or Done when"),
            (["--body", "just a sentence", "--label", "bug"], "no Problem or Wanted or Done when"),
            (["--body", "Problem statement is long.\nWanted to do it.\nDone when we say.", "--label", "bug"], "no Problem"),
            (["--body-file", self.body(GOOD_ISSUE)], "exactly one kind label"),
            (["--body-file", self.body(GOOD_ISSUE), "--label", "urgent"], "exactly one kind label"),
            (["--body-file", self.body(GOOD_ISSUE), "--label", "bug", "--label", "docs"], "exactly one kind label"),
            (["--body-file", self.body(GOOD_ISSUE), "--label", "bug,change"], "exactly one kind label"),
        )
        for tail, sentence in cases:
            with self.subTest(tail):
                done = self.run_gh(*base, *tail)
                self.refused(done, sentence)
                self.assertIn("issue-open" if "no " in sentence else "gh label create", done.stderr)

    @pruned
    def test_a_well_formed_issue_goes_through_and_other_labels_do_not_count(self):
        for tail in (["--label", "bug"], ["--label", "Flaky Test"], ["--label", "change", "--label", "help wanted"], ["-l", "docs,urgent"], ["--label=question"]):
            with self.subTest(tail):
                args = ["issue", "create", "--title", "t", "--body-file", self.body(GOOD_ISSUE), *tail]
                self.passed(self.run_gh(*args), *args)
        for body in ("**Problem.** a\n**Wanted.** b\n**Done when.** c\n", "### Problem\na\n### Wanted\nb\n### Done when\nc\n", "problem:\na\nWANTED\nb\ndone when:\nc\n"):
            args = ["issue", "new", "--title", "t", "--body", body, "--label", "bug"]
            self.passed(self.run_gh(*args), *args)

    # ---- closing issues -----------------------------------------------------------------------------------------------------------------------------

    def test_an_issue_closes_only_with_a_merged_linked_pull_request_or_as_not_planned_with_a_comment(self):
        env = {"FAKE_ISSUES": json.dumps(OPEN), "FAKE_CLOSED_BY": json.dumps({"5": [PULL % 9]}), "FAKE_PR_STATES": json.dumps({PULL % 9: "OPEN"})}
        for tail in ([], ["--reason", "completed"], ["--reason", "not planned"], ["--reason", "not planned", "--comment", "  "], ["--comment", "moot"],
                     ["--duplicate-of", "4"], ["--reason", "duplicate", "--comment", "same as 4"]):
            with self.subTest(tail):
                self.refused(self.run_gh("issue", "close", "5", *tail, env=env), "an issue closes only with a merged pull request linked to it")
        for args in (["issue", "close", "5", "--reason", "not planned", "--comment", "moot: the file is gone"], ["issue", "close", "5", "-r", "not planned", "-c", "dup of #4"]):
            self.passed(self.run_gh(*args, env=env), *args)
        env["FAKE_PR_STATES"] = json.dumps({PULL % 9: "MERGED"})
        for args in (["issue", "close", "5"], ["issue", "close", "5", "--reason", "completed", "--comment", "done in #9"]):
            self.passed(self.run_gh(*args, env=env), *args)
        no_pr = {"FAKE_ISSUES": json.dumps(OPEN)}
        self.refused(self.run_gh("issue", "close", "5", env=no_pr), "an issue closes only")
        self.refused(self.run_gh("issue", "close", env=env), "an issue closes only")

    # ---- closing with a comment that cites a merged pull request -------------------------------------------------------------------------------------

    CITES = "an issue closes only with a merged pull request linked to it"

    def cite_env(self, prs, issue=None, **more):
        return {"FAKE_ISSUES": json.dumps(issue or OPEN), "FAKE_PRS": json.dumps(prs), **{k: v if isinstance(v, str) else json.dumps(v) for k, v in more.items()}}

    def close(self, comment, prs, *flags, env=None, issue="5", reason="completed"):
        tail = ["--reason", reason] if reason else []
        (self.home / ".local" / "state" / "gh-wrapper" / "policy.jsonl").unlink(missing_ok=True)
        return self.run_gh("issue", "close", issue, *tail, "--comment", comment, *flags, env=self.cite_env(prs, **(env or {})))

    def allow_close(self, comment, prs, *flags, **kw):
        done = self.close(comment, prs, *flags, **kw)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.writes()[0][:3], ["issue", "close", kw.get("issue", "5")])
        return done

    def pr_reads(self):
        return [c["argv"] for c in self.real_calls() if c["argv"][:2] == ["pr", "view"] and "state,title,body" in c["argv"]]

    def merged(self, body="Closes #5", title="a change", state="MERGED"):
        return {"state": state, "title": title, "body": body}

    def test_a_close_citing_a_merged_pull_request_in_this_repository_that_mentions_the_issue_goes_through(self):
        for comment in ("Landed in #9", "Landed in someone/other#9", "Landed in https://github.com/someone/other/pull/9", "Closing #5, landed in #9.",
                        "Landed in (#9)", "Landed in **#9**", "Landed in SOMEONE/Other#9"):
            with self.subTest(comment):
                self.allow_close(comment, {"9": self.merged()})
                self.assertEqual(self.pr_reads(), [["pr", "view", "9", "-R", "github.com/someone/other", "--json", "state,title,body"]])
        for pr in (self.merged(body="fixes https://github.com/someone/other/issues/5"), self.merged(title="fix #5", body=""), self.merged(title="x", body="a (#5) b"),
                   {"state": "MERGED", "title": "fix #5", "body": None}):
            with self.subTest(pr):
                self.allow_close("Landed in #9", {"9": pr})

    def test_the_close_arguments_reach_the_real_gh_untouched_in_every_spelling_of_the_flags_and_the_issue(self):
        env = {"FAKE_ISSUES": json.dumps({"5": OPEN["5"]}), "FAKE_PRS": json.dumps({"9": self.merged()})}
        for args in (["issue", "close", "5", "-r", "completed", "-c", "Landed in #9"], ["issue", "close", "5", "-R", "someone/other", "--reason", "completed", "--comment", "in #9"],
                     ["issue", "close", ISSUE % 5, "--reason", "completed", "--comment", "in #9"]):
            with self.subTest(args):
                env["FAKE_ISSUES"] = json.dumps({"5": OPEN["5"], ISSUE % 5: OPEN["5"]})
                self.passed(self.run_gh(*args, env=env), *args)

    def test_a_later_citation_is_tried_when_an_earlier_one_does_not_qualify(self):
        prs = {"8": self.merged(state="OPEN"), "10": self.merged(body="nothing"), "9": self.merged()}
        self.allow_close("Landed in #7 #8 #10 #9 #9", prs)
        self.assertEqual([r[2] for r in self.pr_reads()], ["7", "8", "10", "9"])
        self.allow_close("Closing #5, landed in #9", prs)
        self.assertEqual([r[2] for r in self.pr_reads()], ["9"])      # the issue itself is never looked up as a pull request
        self.refused(self.close("Landed in #8 and #10", prs), self.CITES)
        self.assertEqual([r[2] for r in self.pr_reads()], ["8", "10"])
        done = self.allow_close("Landed in #9", prs)
        log = [r for r in self.policy_log() if r["rule"] == "close-rule" and r["outcome"] == "allowed"]
        self.assertEqual((log[-1]["rule"], log[-1]["kind"], log[-1]["pr"]), ("close-rule", "cited-merged-pr", "someone/other#9"))
        self.assertEqual(done.stdout, "real gh out\n")

    def test_a_close_whose_cited_pull_request_does_not_qualify_is_refused_with_the_new_way_in_the_sentence(self):
        nine = lambda **kw: {"9": self.merged(**kw)}      # noqa: E731
        cases = [("#9", nine(state="OPEN")), ("#9", nine(state="CLOSED")), ("#9", nine(body="no mention")), ("#9", nine(body="#50 and #55 and #5c6370")),
                 ("#9", nine(body="other/repo#5 and x-other/repo#5")), ("#9", nine(body="https://github.com/someone/other/pull/5")),
                 ("#9", nine(body="https://github.com/someone/other/issues/50")), ("#9", nine(body="https://github.com/else/where/issues/5")),
                 ("#9", {}), ("", nine()), ("   ", nine()), ("no pull request cited", nine()), ("only #5 itself", nine()),
                 ("Landed in other/repo#9", nine()), ("Landed in x-other/repo#9", {"9": self.merged()}), ("Landed in ?#9", nine()), ("Landed in #99", nine()),
                 ("Landed in https://github.com/someone/other/pull/90", nine()), ("Landed in https://github.com/someone/other/issues/9", nine()),
                 ("Landed in https://github.com/else/where/pull/9", nine()), ("Landed in https://example.com/someone/other/pull/9", nine()),
                 ("Landed in #9abc", nine())]
        for comment, prs in cases:
            with self.subTest(comment, prs=prs):
                done = self.close(comment, prs)
                self.refused(done, "or `--reason completed` with a `--comment` that cites a merged pull request in this repository that mentions the issue.")
                self.assertIn(self.CITES, done.stderr)

    def test_a_cited_pull_request_of_another_repository_is_never_looked_up(self):
        for comment in ("Landed in else/where#9", "Landed in https://github.com/else/where/pull/9", "Landed in https://example.com/someone/other/pull/9"):
            with self.subTest(comment):
                self.refused(self.close(comment, {"9": self.merged()}), self.CITES)
                self.assertEqual(self.pr_reads(), [])

    def test_only_reason_completed_opens_the_new_way(self):
        prs = {"9": self.merged()}
        for reason in ("duplicate", "not planned", "Completed", "", None):
            with self.subTest(reason):
                if reason == "not planned":
                    done = self.run_gh("issue", "close", "5", "--reason", reason, env=self.cite_env(prs))      # no comment: still refused
                else:
                    done = self.close("Landed in #9", prs, reason=reason) if reason is not None else self.close("Landed in #9", prs, reason=None)
                self.refused(done, self.CITES)
        self.refused(self.run_gh("issue", "close", "5", "--duplicate-of", "4", "--comment", "Landed in #9", env=self.cite_env(prs)), self.CITES)
        self.refused(self.run_gh("issue", "close", "--reason", "completed", "--comment", "in #9", env=self.cite_env(prs)), self.CITES)
        self.refused(self.run_gh("issue", "close", "5", "--reason", "completed", "--comment", "in #9", "--comment", "", env=self.cite_env(prs)), self.CITES)      # gh uses the last
        self.passed(self.run_gh("issue", "close", "5", "--reason", "not planned", "--comment", "moot", env=self.cite_env(prs)), "issue", "close", "5", "--reason", "not planned",
                    "--comment", "moot")

    def test_a_close_fails_closed_when_a_read_fails_or_comes_back_in_an_unexpected_shape(self):
        prs = {"9": self.merged()}
        raw = lambda fields, text: {"FAKE_RAW": {fields: text}}      # noqa: E731
        cases = [("pr read fails", {}, {}), ("issue unknown", {"issue": {"6": OPEN["5"]}}, prs),
                 ("issue null", raw("number,url", "null"), prs), ("issue list", raw("number,url", "[1]"), prs), ("issue not json", raw("number,url", "garbage"), prs),
                 ("number string", raw("number,url", json.dumps({"number": "5", "url": ISSUE % 5})), prs),
                 ("number bool", raw("number,url", json.dumps({"number": True, "url": "https://github.com/someone/other/issues/1"})), prs),
                 ("url not issues", raw("number,url", json.dumps({"number": 5, "url": PULL % 5})), prs),
                 ("url number differs", raw("number,url", json.dumps({"number": 5, "url": ISSUE % 6})), prs),
                 ("url missing", raw("number,url", json.dumps({"number": 5})), prs),
                 ("pr null", raw("state,title,body", "null"), prs), ("pr list", raw("state,title,body", "[]"), prs), ("pr state list", raw("state,title,body", '{"state": ["MERGED"]}'), prs),
                 ("pr body not text", raw("state,title,body", json.dumps({"state": "MERGED", "title": 5, "body": ["#5"]})), prs),
                 ("pr body null and no mention", raw("state,title,body", json.dumps({"state": "MERGED", "title": "t", "body": None})), prs)]
        for name, env, issue_prs in cases:
            with self.subTest(name):
                env = dict(env)
                issue = env.pop("issue", None)
                if not issue:
                    done = self.close("Landed in #9", issue_prs, env=env)
                else:
                    (self.home / ".local" / "state" / "gh-wrapper" / "policy.jsonl").unlink(missing_ok=True)
                    done = self.run_gh("issue", "close", "5", "--reason", "completed", "--comment", "Landed in #9", env=self.cite_env(prs, issue=issue))
                self.refused(done, self.CITES)
                self.assertEqual([r["kind"] for r in self.policy_log()], [None])      # a refusal by design, not a crash

    def test_a_malformed_linked_pull_request_read_refuses_by_design_and_the_cited_way_still_gets_its_turn(self):
        prs = {"9": self.merged()}
        for text in ("[1]", "null", json.dumps({"closedByPullRequestsReferences": 5}), json.dumps({"closedByPullRequestsReferences": ["x"]}),
                     json.dumps({"closedByPullRequestsReferences": [{"url": None}]}), json.dumps({"closedByPullRequestsReferences": [{"url": ""}]})):
            with self.subTest(text):
                done = self.close("Landed in #9", {}, env={"FAKE_RAW": {"closedByPullRequestsReferences": text}})
                self.refused(done, self.CITES)
                self.assertEqual([r["kind"] for r in self.policy_log()], [None])
                self.assertIn(["issue", "view", "5", "--json", "number,url"], [c["argv"] for c in self.real_calls()])
                done = self.close("Landed in #9", prs, env={"FAKE_RAW": {"closedByPullRequestsReferences": text}})
                self.assertEqual(done.returncode, 0, done.stderr)      # the cited way allows it: the malformed linked read is only "not linked"

    # ---- the unforeseen crash: `issue close` fails closed ---------------------------------------------------------------------------------------------

    def fake_call(self, klass, *args):
        from types import SimpleNamespace
        flags = [(a[2:], v) for a, v in zip(args[::2], args[1::2])]
        return SimpleNamespace(klass=klass, parsed=(flags, [klass.split()[1], "5"]), real=str(self.realbin / "gh"))

    def test_a_crash_inside_the_close_decision_refuses_the_close_and_logs_a_check_error(self):
        from unittest import mock
        from gh_layers import Stop
        state = self.tmp / "state"
        env = {"XDG_STATE_HOME": str(state), "FAKE": str(self.fake), **self.cite_env({"9": self.merged()})}
        call = self.fake_call("issue close", "--reason", "completed", "--comment", "Landed in #9")
        line = lambda: [json.loads(l) for l in (state / "gh-wrapper" / "policy.jsonl").read_text().splitlines()]      # noqa: E731
        with mock.patch.dict(os.environ, env), mock.patch.object(P, "enabled", return_value=True):
            P.before(call)      # the control: with nothing patched the qualifying close is allowed
            self.assertEqual([(r["outcome"], r["kind"], r["pr"]) for r in line()], [("allowed", "cited-merged-pr", "someone/other#9")])
            for name, boom in (("read_cited_merged", RuntimeError), ("cited_prs", ValueError), ("close_way", KeyError)):
                with self.subTest(name):
                    (state / "gh-wrapper" / "policy.jsonl").unlink()
                    with mock.patch.object(P, name, side_effect=boom("x")):
                        with self.assertRaises(Stop) as caught:
                            P.before(call)
                    self.assertEqual(caught.exception.rc if hasattr(caught.exception, "rc") else caught.exception.args[0], 1)
                    self.assertIn("cites a merged pull request in this repository", str(caught.exception.args[1] if len(caught.exception.args) > 1 else caught.exception))
                    self.assertEqual([(r["rule"], r["outcome"], r["kind"], r["pr"]) for r in line()], [("close-rule", "refused", "check-error", None)])
            with mock.patch.object(P, "refusal", side_effect=KeyError("x")), self.assertRaises(KeyError):      # another class: the seam keeps its fail-open rule
                P.before(self.fake_call("pr merge", "--rebase", "x"))

    def test_a_log_that_cannot_be_written_never_stops_the_refusal(self):
        from unittest import mock
        from gh_layers import Stop
        call = self.fake_call("issue close", "--reason", "completed")
        with mock.patch.object(P, "enabled", return_value=True), mock.patch.object(P, "log", side_effect=OSError("disk")), self.assertRaises(Stop):
            P.before(call)

    def test_every_close_the_rules_judge_is_one_close_rule_line_and_only_the_cited_way_names_a_pull_request(self):
        env = {"FAKE_ISSUES": json.dumps(OPEN), "FAKE_CLOSED_BY": json.dumps({"5": [PULL % 9]}), "FAKE_PR_STATES": json.dumps({PULL % 9: "MERGED"}), "FAKE_PRS": json.dumps({"9": self.merged()})}
        self.run_gh("issue", "close", "5", "--reason", "not planned", "--comment", "moot secret 4242", env=env)
        self.run_gh("issue", "close", "5", env=env)
        env["FAKE_CLOSED_BY"] = "{}"
        self.run_gh("issue", "close", "5", "--reason", "completed", "--comment", "Landed in #9 secret 4242", env=env)
        self.run_gh("issue", "close", "5", "--reason", "completed", "--comment", "Landed in #8 secret 4242", env=env)
        log = [r for r in self.policy_log() if r["rule"] != "agent-header"]      # a closing note is also one line of the header rule (test_gh_comment.py)
        self.assertEqual([(r["rule"], r["outcome"], r["kind"], r["pr"]) for r in log], [("close-rule", "allowed", "not-planned", None), ("close-rule", "allowed", "linked-pr", None),
                                                                                     ("close-rule", "allowed", "cited-merged-pr", "someone/other#9"), ("close-rule", "refused", None, None)])
        self.assertEqual([r["reason"] for r in log], ["not-planned", "linked-pr", "cited-merged-pr", "rule-not-met"])
        self.assertNotIn("secret", (self.home / ".local" / "state" / "gh-wrapper" / "policy.jsonl").read_text())

    def test_the_references_in_a_comment_are_read_as_a_person_writes_them(self):
        for text in ("(#9)", "#9.", "#9,", "**#9**", "see #9"):
            self.assertEqual(P.cited_prs(text, "github.com", "a/b", 1), [9], text)
            self.assertTrue(P.mentions_issue(text, "github.com", "a/b", 9), text)
        for text in ("#9abc", "x-#9", "a#9", "?#9", "#5c6370"):
            self.assertEqual(P.cited_prs(text, "github.com", "a/b", 1), [], text)
        self.assertEqual(P.cited_prs("#99", "github.com", "a/b", 1), [99])
        self.assertFalse(P.mentions_issue("#99 #5c6370", "github.com", "a/b", 9))
        self.assertFalse(P.mentions_issue("#5c6370", "github.com", "a/b", 5))
        self.assertEqual(P.cited_prs("#8 a/b#9 https://github.com/a/b/pull/7 c/d#6 #8", "github.com", "a/b", 1), [8, 9, 7])
        self.assertFalse(P.mentions_issue("a/b#9", "github.com", "a/b", 9))
        self.assertTrue(P.mentions_issue("https://GitHub.com/A/B/issues/9", "github.com", "a/b", 9))

    # ---- every refusal is one line in the policy log -------------------------------------------------------------------------------------------------

    def test_each_refusal_is_one_log_line_with_its_rule_and_never_the_text(self):
        self.run_gh("pr", "merge", "5", "--merge", env={"GH_CALLER": "someone"})
        self.run_gh("issue", "close", "5", "--comment", "secret words 4242")
        self.run_gh("issue", "create", "--title", "private title", "--body", "bare")
        log = self.policy_log()
        self.assertEqual([(r["rule"], r["outcome"], r["class"]) for r in log], [("squash-only", "refused", "pr merge"), ("close-rule", "refused", "issue close"),
                                                                            ("issue-form", "refused", "issue create")])
        self.assertEqual(log[0]["who"], "someone")
        self.assertEqual([(r["reason"], r["marker"]) for r in log], [("rule-not-met", False)] * 3)
        text = (self.home / ".local" / "state" / "gh-wrapper" / "policy.jsonl").read_text()
        for word in ("secret words", "4242", "private title"):
            self.assertNotIn(word, text)

    # ---- a flag the wrapper cannot read -------------------------------------------------------------------------------------------------------------

    @pruned
    def test_a_flag_that_is_not_in_the_table_is_refused_for_these_commands_only(self):
        self.refused(self.run_gh("pr", "merge", "5", "--squash", "--no-such-flag"), "not in the wrapper's table")
        self.assertEqual([(r["rule"], r["reason"]) for r in self.policy_log()], [("squash-only", "unreadable-call")])
        done = self.run_gh("pr", "view", "5", "--no-such-flag")      # another command: left alone
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
