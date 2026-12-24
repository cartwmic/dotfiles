"""How the leak-guard check reads the verb of a gh command (decide in scripts/gh-wrapper), one decision at a time, in this process. No gh runs here; test_gh_wrapper.py sends
whole calls through the installed layout.
    python3 tests/leak-guard/test_gh_verb_units.py
"""
import unittest

from test_gh_comment_units import COMMENTS, Units, W

REPOS = {("github.com", "o/r")}
TEXT = "SECRETWORD of the call"
AT = ["-R", "o/r"]
GRAPHQL = ("graphql?x=1", "graphql#x", "graphql/", "graphql/x", "//graphql", "./graphql", "x/../graphql", "%67raphql", "GraphQL", "api/graphql/", "https://api.github.com//graphql", "HTTPS://API.github.com:443/graphql")
MUTATION = ["-f", "query=mutation($b:String!){addComment(input:{body:$b}){clientMutationId}}", "-f", "b=" + TEXT]
SAME_REPOSITORY = ("REPOS/O/R", "https://API.GitHub.com/repos/o/r", "HTTPS://api.github.com/repos/o/r", "https://api.github.com:443/repos/o/r", "https://api.github.com./repos/o/r", "https://u@api.github.com/repos/o/r",
                   "https://Uploads.github.com:443/repos/o/r", "https://api.github.com//repos/o/r")      # read as repos/o/r
UNCLEAR = ("repos/%6f/r", "repos/o%2Fr", "%72epos/o/r", "repos/./o/r", "repos/o/./r", "repos/x/../o/r", "repos/x/y/../../o/r", "repos/x/y/%2e%2e/%2E%2E/o/r", "gists/../repos/o/r", "repos//o/r", "//repos/o/r", "./repos/o/r",
           "api/v3/repos/o//r", "repos/%6f/r.git", "repos/{owner}/r", "repos/o/{repo}")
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
            for words in (["", "frobnicate"], ["", "new", "--body", TEXT], ["", "view", "5"], ["--draft=true", "", "new", "--body", TEXT], ["--draft=true", "-R", "", "new", "--body", TEXT], ["", "--body=" + TEXT], ["--body=" + TEXT, ""]):
                with self.subTest(group=group, words=words):
                    self.refused(group, *words)

    def test_an_api_call_is_refused_when_its_endpoint_is_guarded_and_api_is_not_first(self):
        self.refused("", "api", COMMENTS, "-f", "body=" + TEXT)
        self.refused("", "api", COMMENTS, "-f", "body=" + TEXT, repo="x/y")      # the endpoint names the repository

    def test_other_calls_that_do_not_start_with_the_group_run_when_they_are_aimed_elsewhere(self):
        for args in (["-R", "x/y", "pr", "list", "--search", "comment"], ["-R", "x/y", "pr", "list", "--search", "pr", "--label", "close"], ["-R", "x/y", "pr", "comment", "5", "--body", "issue comment"],
                     ["-R", "x/y", "pr", "list", "-SPR o/r"]):
            with self.subTest(args):
                self.assertEqual(self.outcome(*args, repo="x/y"), ("as is",))

    def test_the_repository_a_call_names_is_found_in_every_form(self):
        for args, want in ((["-dRo/r"], ["o/r"]), (["-dR=o/r"], ["o/r"]), (["-dsRo/R"], ["o/R"]), (["-Ro/r"], ["o/r"]), (["-R=o/r"], ["o/r"]), (["-R", "o/r"], ["o/r"]), (["--repo=o/r"], ["o/r"]), (["--Ro/r", "-d", "R", "-R"], [])):
            with self.subTest(args):
                self.assertEqual(W.raw_repo_flags(args), want)
        for flag in ("-dRo/r", "-dR=o/r", "-dRgithub.com/o/r", "-dRhttps://github.com/o/r"):
            with self.subTest(flag=flag):
                self.refused(flag, "pr", "close", "5", "--comment", TEXT, repo="x/y")
        for words in (["pr", "", "close", "5"], ["pr", "--frob", "close", "5"]):
            for flag in ("-dRo/r", "-dR=o/r", "-dRgithub.com/o/r", "-dRhttps://github.com/o/r"):
                with self.subTest(words=words, flag=flag):
                    if "h" in flag:      # read as a help flag (help_token): only help is shown
                        self.assertEqual(self.outcome(*words, flag, "--comment", TEXT, repo="x/y"), ("help", ["pr", "--help"] if "" in words else ["pr", "close", "--help"]))
                    else:
                        self.refused(*words, flag, "--comment", TEXT, repo="x/y")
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

    def test_a_graphql_mutation_is_read_in_every_form_of_its_address(self):
        for address in ("graphql", *GRAPHQL):
            with self.subTest(address):
                self.assertEqual(self.outcome("api", address, *MUTATION, repo="x/y"), ("read", "api graphql"))
                self.assertEqual(self.outcome("api", address, "-f", "query={viewer{login}}", repo="x/y"), ("as is",))
                self.assertEqual(self.outcome("api", address, *MUTATION, "--help", repo="x/y"), ("help", ["api", "--help"]))
                self.refused("api", address, "--frob", *MUTATION, repo="x/y", says="a flag this wrapper does not know")

    def test_a_graphql_call_that_can_write_is_refused_when_api_is_not_first(self):
        for lead in ([""], ["-X", "POST"], ["-XPOST"], ["--method=POST"], ["-i=true"], ["", "", "-X", "POST"], ["-f", "x=y"]):
            for address in ("graphql", *GRAPHQL):
                with self.subTest(lead=lead, address=address):
                    self.refused(*lead, "api", address, *MUTATION, repo="x/y")
        for args in (["-X", "GET", "api", "graphql/x"], ["-X", "POST", "api", "graphql", "--help"]):      # neither sends anything
            with self.subTest(args):
                self.assertEqual(self.outcome(*args, repo="x/y"), ("as is",))

    def test_the_repository_in_the_address_of_a_write_is_read_or_the_write_is_refused(self):
        for address in SAME_REPOSITORY:
            with self.subTest(address):
                self.assertEqual(self.outcome("api", address + "/issues", "-f", "body=" + TEXT, repo="x/y"), ("read", "api"))
                self.refused("-X", "POST", "api", address + "/issues", "-f", "body=" + TEXT, repo="x/y")
        for host in ("GitHub.com", "API.github.com"):
            self.assertEqual(self.outcome("api", "--hostname", host, COMMENTS, "-f", "body=" + TEXT, repo="x/y"), ("read", "api"))
        for address in UNCLEAR:
            with self.subTest(address):
                self.refused("api", address + "/issues", "-f", "body=" + TEXT, repo="x/y", says="write the address as repos/<owner>/<name>/...")
                self.refused("api", address + "/issues", "--frob", "-f", "body=" + TEXT, repo="x/y", says="a flag this wrapper does not know")
                self.refused("-X", "POST", "api", address + "/issues", "-f", "body=" + TEXT, repo="x/y")
                self.assertEqual(self.outcome("api", address + "/issues", repo="x/y"), ("as is",))      # a read
        for lead in ([""], ["-X", "POST"], ["-i=true"]):
            for address in ("repositories/1/issues", "repositories//1/issues", "https://api.github.com/repositories/1/issues"):
                with self.subTest(lead=lead, address=address):
                    self.refused(*lead, "api", address, "-f", "body=" + TEXT, repo="x/y")
        self.assertEqual(self.outcome("-X", "GET", "api", "repositories/1/issues", repo="x/y"), ("as is",))
        self.refused("api", "repositories//1/issues", "-f", "body=" + TEXT, repo="x/y", says="numeric id")

    def test_a_switch_with_a_value_in_an_api_call_is_read(self):
        send = ["-f", "body=" + TEXT]
        for switch in ("-i=true", "-i=false"):
            for args in ([switch, COMMENTS, *send], [COMMENTS, switch, *send], [COMMENTS, *send, switch]):
                with self.subTest(args):
                    self.assertEqual(self.outcome("api", *args, repo="x/y"), ("read", "api"))
            self.assertEqual(self.outcome("api", switch, "graphql", *MUTATION, repo="x/y"), ("read", "api graphql"))
            self.assertEqual(self.outcome("api", switch, COMMENTS, repo="x/y"), ("as is",))
            self.assertEqual(self.outcome("api", switch, "repos/x/y/issues", *send, repo="x/y"), ("as is",))
        for args in ([COMMENTS, "--frob", *send], ["graphql", "--frob", *MUTATION]):
            with self.subTest(args):
                self.refused("api", *args, repo="x/y", says="a flag this wrapper does not know")

    def test_the_query_in_the_address_of_a_checked_write_is_read(self):
        for query in ("body=" + TEXT, "x=1&body=" + TEXT.replace(" ", "%20"), "body=" + TEXT.replace(" ", "+"), "body=%53" + TEXT[1:]):
            with self.subTest(query), self.home(GH_REPO="x/y", GH_HOST="github.com"):
                for args in (["-X", "POST", COMMENTS + "?" + query], ["-X", "POST", "graphql?query=mutation{x}&" + query]):
                    _, texts, _ = W.decide(["api", *args], REPOS)
                    self.assertIn(TEXT.encode(), [data for _, data in texts.items])
        self.assertEqual(self.outcome("api", "-X", "POST", "repos/x/y/issues?body=" + TEXT, repo="x/y"), ("as is",))

    def test_api_calls_to_other_places_run_as_they_are(self):
        send = ["-f", "title=" + TEXT]
        for args in (["repos/x/y/labels/good%20first%20issue", "-X", "PATCH", *send], ["repos/x/y/labels/good first issue", "-X", "PATCH", *send], ["repos/x/y/contents/a%2Fb/../c", "-X", "PUT", *send],
                     ["repos/x/y/issues", "--frob", *send], ["repos/x/y/issues", *send, "-i=true"], ["-i=true", "repos/x/y/issues", *send], ["repos/{owner}/{repo}/issues", *send], ["repos/:owner/:repo/issues", *send],
                     ["repos/x/y.git/issues", *send], ["https://API.github.com:443/repos/X/Y/issues", *send], ["gists", *send], ["user/repos", *send], ["orgs/x/repos", *send], ["markdown", *send],
                     ["projects/1/columns", *send], ["projects/columns/cards/1", *send], ["app/installations/1/access_tokens", *send], ["codespaces/x", *send], ["user/codespaces/x/y%20z", *send]):
            with self.subTest(args):
                self.assertEqual(self.outcome("api", *args, repo="x/y"), ("as is",))
        for args in (["", "issue", "list", "--label", "api"], ["", "issue", "list", "--label", "api", "graphql"], ["-X", "POST", "api", "repos/x/y/issues", *send], ["", "api", "projects/1/columns", *send]):
            with self.subTest(args):
                self.assertEqual(self.outcome(*args, repo="x/y"), ("as is",))

    def test_how_the_layers_class_an_api_call_does_not_depend_on_the_leak_check(self):
        read = ["-f", "query={viewer{login}}"]
        self.assertEqual(W.api_facts(["api", "graphql", *read]), ("POST", "graphql", False))
        self.assertEqual(W.api_facts(["api", "graphql?x=1", *read]), ("POST", "graphql?x=1", None))
        self.assertEqual(W.api_facts(["api", "graphql/x", *read]), ("POST", "graphql/x", None))
        self.assertEqual(W.layer_command(["-X", "GET", "api", "graphql/x"]), ("", None))
        self.assertEqual(W.layer_command(["-X", "GET", "api", "graphql/"]), ("api", None))


if __name__ == "__main__":
    unittest.main()
