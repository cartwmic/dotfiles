"""How the leak-guard check reads the verb of a gh command and the endpoint of `gh api` (decide in scripts/gh-wrapper), one decision at a time, in this process. No gh runs here; test_gh_wrapper.py sends
whole calls through the installed layout.
    python3 tests/leak-guard/test_gh_verb_units.py
"""
import unittest

from test_gh_comment_units import COMMENTS, Units, W

REPOS = {("github.com", "o/r")}
TEXT = "SECRETWORD of the call"
AT = ["-R", "o/r"]
NEEDS = {("pr", "merge"): ["--squash"], ("pr", "review"): ["--comment"], ("release", "create"): ["v1"]}      # what gh would otherwise ask for on a terminal


def text_commands():
    """(group, verb, the arguments after the verb, with TEXT behind every flag that carries text) of each command whose text is read."""
    for (group, verb), kinds in W.TEXT.items():
        yield group, verb, NEEDS.get((group, verb), []) + [w for flag, kind in kinds.items() if kind not in W.FROM_FILE for w in ("--" + flag, TEXT)]


class Verb(Units):
    def outcome(self, *args, repo="o/r"):
        """("read", command name), ("refused", message), ("help", argument list) or ("as is",) for a call from a folder whose repository is `repo`."""
        with self.home(GH_REPO=repo, GH_HOST="github.com"):
            try:
                name, texts, _ = W.decide(list(args), REPOS)
            except W.Refuse as r:
                return "refused", str(r)
            except W.Help as h:
                return "help", h.argv
        if not name:
            return ("as is",)
        self.assertIn(TEXT.encode(), [data for _, data in texts.items])
        return "read", name

    def refused(self, *args, says="right after `gh`", **kw):
        got = self.outcome(*args, **kw)
        self.assertEqual(got[0], "refused", got)
        self.assertIn(says, got[1])
        self.assertNotIn("SECRETWORD", got[1])

    def test_the_text_of_every_command_is_read_when_its_words_come_first(self):
        for group, verb, rest in text_commands():
            for args in ([group, verb, *rest], [group, *AT, verb, *rest], [group, "-Ro/r", verb, *rest], [group, "--repo=o/r", verb, *rest], [group, verb, *rest, *AT]):
                with self.subTest(args):
                    self.assertEqual(self.outcome(*args), ("read", "%s %s" % (group, verb)))

    def test_a_call_whose_verb_cannot_be_told_is_refused_for_every_command(self):
        for group, verb, rest in text_commands():
            for words in (["", group, verb], [group, "", verb], ["", group, "", verb], [group, "", "", verb], [group, *AT, "", verb], [group, "", *AT, verb], [*AT, group, "", verb],
                          [group, "--draft=true", "", verb], [group, "-", verb]):
                with self.subTest(words):
                    self.refused(*words, *rest)

    def test_a_word_after_the_verb_is_an_argument_of_the_command(self):
        self.assertEqual(self.outcome("pr", "comment", "", "--body", TEXT), ("read", "pr comment"))

    def test_flags_before_the_group_and_the_verb(self):
        for group, verb, rest in text_commands():
            for words in ([*AT, group, verb], ["--repo=o/r", group, verb], ["--body", TEXT, group, verb], [group, "--body", TEXT, verb], [group, "--body=" + TEXT, verb], [group, "-d=true", verb],
                          [group, "--", verb]):
                with self.subTest(words):
                    self.refused(*words, *rest)

    def test_a_quoted_a_capitalised_and_a_padded_verb_is_no_verb_of_the_group(self):
        for group, verb, rest in text_commands():
            for word in ("'%s'" % verb, '"%s"' % verb, verb.capitalize(), verb.upper(), " " + verb, verb + " "):
                with self.subTest(group=group, word=word):
                    self.refused(group, word, *rest, says="is not a command this wrapper knows")

    def test_every_group_that_has_verbs_is_refused_when_a_word_follows_and_no_verb_is_found(self):
        for group in sorted(W.BUILTIN):
            for words in (["", "frobnicate"], ["", "new", "--body", TEXT], ["", "view", "5"], ["--draft=true", "", "new", "--body", TEXT], ["--draft=true", "-R", "", "new", "--body", TEXT]):
                with self.subTest(group=group, words=words):
                    self.refused(group, *words)

    def test_an_api_call_is_refused_when_its_endpoint_is_guarded_and_api_is_not_first(self):
        self.refused("", "api", COMMENTS, "-f", "body=" + TEXT)
        self.refused("", "api", COMMENTS, "-f", "body=" + TEXT, repo="x/y")      # the endpoint names the repository
        self.assertEqual(self.outcome("", "api", "repos/x/y/issues/5/comments", "-f", "body=" + TEXT, repo="x/y"), ("as is",))

    def test_an_api_call_that_may_be_aimed_at_any_repository_is_checked_from_any_folder(self):
        send = ["-f", "query=mutation($b:String!){addComment(input:{body:$b}){clientMutationId}}", "-f", "b=" + TEXT]
        for lead in (["-X", "POST"], ["-XPOST"], ["--method=POST"], ["--hostname", "github.com"], [""], ["", "-X", "POST"], ["-i"], ["--help", "--help=false"]):
            for endpoint in ("graphql", "/graphql", "https://api.github.com/graphql", "repositories/1/issues/5/comments"):
                with self.subTest(lead=lead, endpoint=endpoint):
                    self.refused(*lead, "api", endpoint, *send, repo="x/y", says="Put `api` right after `gh`")
        self.assertEqual(self.outcome("api", "graphql", *send, repo="x/y"), ("read", "api graphql"))

    def test_the_endpoint_is_read_the_same_in_every_form(self):
        for endpoint, want in (("graphql", ("", "graphql")), ("/graphql", ("", "graphql")), ("GraphQL", ("", "graphql")), ("graphql?x=1", ("", "graphql")), ("graphql#x", ("", "graphql")), ("./graphql", ("", "graphql")), ("graphql/", ("", "graphql")), ("%67raphql", ("", "graphql")), ("api/graphql", ("", "graphql")),
                               ("https://api.github.com/graphql?x=1", ("api.github.com", "graphql")), ("HTTPS://API.github.com/graphql", ("api.github.com", "graphql")), ("https://ghe.example.test/api/graphql", ("ghe.example.test", "graphql")),
                               ("repos/o/r/issues?per_page=1", ("", "repos/o/r/issues")), ("//repos/O/R", ("", "repos/O/R")), ("https://ghe.example.test/api/v3/repos/o/r", ("ghe.example.test", "repos/o/r")),
                               ("https://api.github.com:443/repos/o/r#x", ("api.github.com:443", "repos/o/r")), ("repositories/1/issues", ("", "repositories/1/issues")), ("graphql/x", ("", "graphql/x")), ("https://api.github.com", ("api.github.com", "")), ("", ("", ""))):
            with self.subTest(endpoint):
                self.assertEqual(W.read_endpoint(endpoint), want)

    def test_an_api_write_is_checked_unless_it_plainly_goes_to_no_guarded_repository(self):
        text = ["-f", "body=" + TEXT]
        for endpoint in ("repos/x", "projects/1", "orgs/%2e%2e/repos/o/r/issues", "user/../repos/o/r/issues", "repos/x%2Fy/issues", "repos/x/y/%2e%2e/%2e%2e/o/r/issues", "repos/x/y/../../o/r/issues", "repos/./x/y/issues", "repos/x//y/issues",
                         "Repos/x/y/issues", "repos/{owner}/y/issues", "repos/:owner/y/issues", "https://api.github.com:443/repos/o/r/issues", "https://API.github.com/repos/o/r/issues"):
            with self.subTest(endpoint):
                self.assertEqual(self.outcome("api", endpoint, *text, repo="x/y"), ("read", "api"))
                self.refused("-X", "POST", "api", endpoint, *text, repo="x/y")
                self.assertEqual(self.outcome("api", endpoint, repo="x/y"), ("as is",))      # a read
        self.assertEqual(self.outcome("api", "--hostname", "API.github.com", "repos/o/r/issues", *text, repo="x/y"), ("read", "api"))
        for endpoint in ("graphql?x=1", "GraphQL"):
            self.assertEqual(self.outcome("api", endpoint, "-f", "query=mutation{x}", *text, repo="x/y"), ("read", "api graphql"), endpoint)
        self.refused("api", "Repositories/1/issues", *text, repo="x/y", says="numeric id")
        for flag in ("--frob", "-i=true"):
            self.refused("api", flag, "repos/x", *text, repo="x/y", says="does not know")
            self.assertEqual(self.outcome("api", "repos/x/y/issues", flag, *text, repo="x/y"), ("as is",))
        self.assertEqual(self.outcome("api", "-i=true", "user", repo="x/y"), ("as is",))      # a clear read
        self.refused("api", "-i=true", "user", says="does not know")
        for endpoint in ("gists", "user/repos", "orgs/x/teams", "/markdown", "repos/x/y/issues", "/repos/x/y/issues?a=1", "https://api.github.com/repos/x/y/labels", "https://uploads.github.com/repos/x/y/releases/1/assets?name=a%20b", "repos/{owner}/{repo}/issues",
                         "repos/:owner/:repo/issues", "repos/a.b/.c-d_e/issues"):
            with self.subTest(endpoint):
                self.assertEqual(self.outcome("api", endpoint, *text, repo="x/y"), ("as is",))
                self.assertEqual(self.outcome("-X", "POST", "api", endpoint, *text, repo="x/y"), ("as is",))
                self.assertEqual(self.outcome("api", endpoint, *text), ("read", "api"))      # the current repository is guarded

    def test_other_calls_that_do_not_start_with_the_group_run_when_they_are_aimed_elsewhere(self):
        for args in (["-X", "GET", "api", "user"], ["--hostname", "github.com", "api", "repositories/1"], ["-X", "POST", "api", "repos/x/y/issues/5/comments", "-f", "body=graphql"], ["--help", "api", "graphql"],
                     ["-R", "x/y", "pr", "list", "--search", "graphql"], ["-R", "x/y", "pr", "list", "--search", "api", "--label", "graphql"], ["-R", "x/y", "pr", "comment", "5", "--body", "api graphql"]):
            with self.subTest(args):
                self.assertEqual(self.outcome(*args, repo="x/y"), ("as is",))

    def test_the_repository_a_call_names_is_found_in_every_form(self):
        for args, want in ((["-dRo/r"], ["o/r"]), (["-dR=o/r"], ["o/r"]), (["-dsRo/R"], ["o/R"]), (["-Ro/r"], ["o/r"]), (["-R=o/r"], ["o/r"]), (["-R", "o/r"], ["o/r"]), (["--repo=o/r"], ["o/r"]), (["--Ro/r", "-d", "R", "-R"], [])):
            with self.subTest(args):
                self.assertEqual(W.raw_repo_flags(args), want)
        for words in (["pr", "", "close", "5"], ["pr", "--frob", "close", "5"]):
            for flag in ("-dRo/r", "-dR=o/r", "-dRgithub.com/o/r", "-dRhttps://github.com/o/r"):
                with self.subTest(words=words, flag=flag):
                    if "h" in flag:      # read as a help flag (help_token): only help is shown
                        self.assertEqual(self.outcome(*words, flag, "--comment", TEXT, repo="x/y"), ("help", ["pr", "--help"] if "" in words else ["pr", "close", "--help"]))
                    else:
                        self.refused(*words, flag, "--comment", TEXT, repo="x/y")
                    self.refused(flag, "pr", "close", "5", "--comment", TEXT, repo="x/y")
            self.assertEqual(self.outcome(*words, "-dRx/y", "--comment", TEXT, repo="x/y"), ("as is",))

    def test_plain_help_and_commands_with_no_verb_run_as_they_are(self):
        for group in sorted(W.BUILTIN):
            for rest in ([], ["--help"], ["-h"], [""], ["", "--help"]):
                with self.subTest(group=group, rest=rest):
                    self.assertEqual(self.outcome(group, *rest), ("as is",))
        for args in ([], ["--version"], ["--help"], ["pr", *AT], ["pr", "--repo=o/r"], ["status"], ["browse"], ["browse", ""], ["completion", "-s", "zsh"], ["search", "", "prs"], ["auth", "status"],
                     ["pr", "view", "5"], ["pr", *AT, "list", "--search", "comment"]):
            with self.subTest(args):
                self.assertEqual(self.outcome(*args), ("as is",))

    def test_help_for_a_verb_that_cannot_be_told_shows_only_help(self):
        self.assertEqual(self.outcome("pr", "", "comment", "--body", TEXT, "--help"), ("help", ["pr", "--help"]))

    def test_a_call_aimed_at_no_guarded_repository_runs_as_it_is(self):
        for args in (["pr", "", "comment"], ["", "pr", "comment"], ["pr", "-R", "x/y", "", "comment"], ["pr", "--draft=true", "", "new"]):
            with self.subTest(args):
                self.assertEqual(self.outcome(*args, "--body", TEXT, repo="x/y"), ("as is",))
        for args in (["pr", "", "comment", *AT], ["pr", "", "comment", "https://github.com/o/r/pull/5"]):      # the call itself names a guarded one
            with self.subTest(args):
                self.refused(*args, "--body", TEXT, repo="x/y")


if __name__ == "__main__":
    unittest.main()
