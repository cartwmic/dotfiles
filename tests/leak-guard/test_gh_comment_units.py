"""The rules behind the agent-written header, one function at a time, in this process: which words are the command (scripts/gh-wrapper), what text a call sends and what
the ruling is (gh_comment_check.py), the header itself (gh_agent_header.py), and the log line of a check that broke (gh_policy.py). No gh runs here;
test_gh_comment.py sends whole calls through the installed layout.
    python3 tests/leak-guard/test_gh_comment_units.py CommandWords
"""
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts/gh-wrapper-lib"
sys.dont_write_bytecode = True      # nothing may appear next to scripts/gh-wrapper
sys.path.insert(0, str(LIB))
import gh_agent_header as H      # noqa: E402
import gh_comment as C           # noqa: E402
import gh_comment_check as K     # noqa: E402
import gh_policy as P            # noqa: E402
from gh_layers import Stop       # noqa: E402

HEAD = "> [!NOTE]\n> 🤖 Agent-assisted reply for @octo-login\n\n"
GOOD, BARE = HEAD + "Fixed.", "Fixed. SECRETWORD"
AGENT = {"CLAUDECODE": "1"}
COMMENTS = "repos/o/r/issues/5/comments"


def load_wrapper():
    loader = importlib.machinery.SourceFileLoader("gh_wrapper_units", str(ROOT / "scripts/gh-wrapper"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


W = load_wrapper()


def call(klass, *flags, at=()):
    """A call as a layer gets it: its command, its flags as (long name, value) pairs, and its positional arguments."""
    return SimpleNamespace(klass=klass, parsed=(list(flags), list(at)))


def unread(klass):
    return SimpleNamespace(klass=klass, parsed=None)


class Units(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def file(self, name, text):
        (self.tmp / name).write_text(text)
        return str(self.tmp / name)

    def unreadable(self, reason, kind, run, *args):
        """The Unreadable that run(*args) raises, after a look at its reason and kind."""
        with self.assertRaises(K.Unreadable) as caught:
            run(*args)
        self.assertEqual((caught.exception.reason, caught.exception.kind), (reason, kind))
        return caught.exception

    @contextlib.contextmanager
    def home(self, policy="on", **marker):
        """This process with a home folder of its own and only the given harness markers."""
        (self.tmp / ".config/gh-wrapper").mkdir(parents=True, exist_ok=True)
        self.file(".config/gh-wrapper/policy", policy + "\n")
        before = dict(os.environ)
        for name in (*P.MARKERS, "GH_CALLER"):
            os.environ.pop(name, None)
        os.environ.update(HOME=str(self.tmp), XDG_STATE_HOME=str(self.tmp / "state"), **marker)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(before)

    def rows(self):
        path = self.tmp / "state/gh-wrapper/policy.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class CommandWords(Units):
    def test_words_first_puts_the_command_first_and_the_flags_before_it_behind(self):
        for args, want in ((["pr", "comment", "5", "--body", "x"], ["pr", "comment", "5", "--body", "x"]),
                           (["-R", "o/r", "pr", "comment", "5"], ["pr", "comment", "-R", "o/r", "5"]), (["--repo", "o/r", "pr", "view"], ["pr", "view", "--repo", "o/r"]),
                           (["--repo=o/r", "pr", "view"], ["pr", "view", "--repo=o/r"]), (["-R=o/r", "pr", "view"], ["pr", "view", "-R=o/r"]), (["-Ro/r", "pr", "view"], ["pr", "view", "-Ro/r"]),
                           (["--help", "pr", "view"], ["pr", "view", "--help"]), (["pr", "-dw", "create"], ["pr", "create", "-dw"]), (["pr", "-a=true", "review", "5"], ["pr", "review", "-a=true", "5"]),
                           (["pr", "-R", "o/r", "comment", "5"], ["pr", "comment", "-R", "o/r", "5"]), (["-R", "a/b", "pr", "--repo=c/d", "view"], ["pr", "view", "-R", "a/b", "--repo=c/d"]),
                           (["-XGET", "api", "user"], ["api", "-XGET", "user"]), (["api", "-X", "GET", "user"], ["api", "-X", "GET", "user"]), (["pr", "comment", "", "-"], ["pr", "comment", "", "-"]),
                           (["frobnicate", "x"], ["frobnicate", "x"]), (["pr"], ["pr"]), ([], [])):
            with self.subTest(args):
                self.assertEqual(W.words_first(args), want)

    def test_words_first_says_none_when_a_flag_may_take_the_next_word_or_a_word_is_empty(self):
        for args in (["--body", "ready", "pr", "comment"], ["pr", "--body", "ready", "comment", "5"], ["-b", "ready", "pr", "comment"], ["-X", "GET", "api", "user"], ["-h", "pr", "comment"],
                     ["", "pr", "comment"], ["pr", "", "comment"], ["-", "pr", "comment"], ["pr", "-", "comment"], ["pr", "--", "comment"], ["-R"], ["pr", "--repo"]):
            with self.subTest(args):
                self.assertIsNone(W.words_first(args))

    def test_layer_command_names_a_command_it_can_tell_and_gives_the_arguments_to_parse(self):
        for args, want in ((["pr", "comment", "5"], ("pr comment", ["pr", "comment", "5"])), (["-R", "o/r", "pr", "comment", "5"], ("pr comment", ["pr", "comment", "-R", "o/r", "5"])),
                           (["--help=false", "pr", "merge", "5"], ("pr merge", ["pr", "merge", "--help=false", "5"])), (["pr", "-R", "o/r", "comment", "5"], ("pr comment", ["pr", "comment", "-R", "o/r", "5"])),
                           (["pr", "-R", "o/r", "view", "5"], ("pr view", ["pr", "view", "-R", "o/r", "5"])), (["api", "-X", "GET", "user"], ("api", ["api", "-X", "GET", "user"])),
                           (["pr", "list", "--search", "comment"], ("pr list", ["pr", "list", "--search", "comment"])), (["frobnicate", "x"], ("unrecognised", ["frobnicate", "x"])), ([], ("", []))):
            with self.subTest(args):
                self.assertEqual(W.layer_command(args), want)

    def test_layer_command_leaves_a_covered_command_it_cannot_tell_unparsed(self):
        for name in W.RULE_COMMANDS:
            group, verb = name.split()
            for args in ([group, "--frob", "ready", verb, "5"], ["--frob", "ready", group, verb, "5"], [group, "", verb], ["", group, verb], ["-x", "ready", group, "-y", "ready", verb]):
                with self.subTest(args):
                    self.assertEqual(W.layer_command(args), (name, None))

    def test_layer_command_has_no_name_for_another_command_behind_a_flag(self):
        for args in (["-R", "o/r", "pr", "view", "5"], ["-R", "o/r", "frobnicate"], ["-R", "o/r", "pr", "list", "--search", "comment"], ["--frob", "x", "pr", "view", "5"], ["--help"]):
            with self.subTest(args):
                self.assertEqual(W.layer_command(args), ("", None))
        self.assertNotIn(W.layer_command(["pr", "--frob", "x", "view", "5"])[0], W.RULE_COMMANDS)

    def test_an_api_call_behind_a_flag_is_no_command_when_it_is_a_clear_read_and_unparsed_otherwise(self):
        for args in (["-X", "GET", "api", "user"], ["-XGET", "api", "user"], ["--method=HEAD", "api", "user"], ["--hostname", "github.com", "api", "user"], ["--help", "api"], ["--help", "api", "graphql"]):
            with self.subTest(args):
                self.assertTrue(W.clear_read(args))
                self.assertEqual(W.layer_command(args), ("", None))
        for args in (["-X", "GET", "api", COMMENTS, "-f", "per_page=10"], ["--hostname", "github.com", "api", "graphql", "-f", "query={ viewer { login } }"],
                     ["--hostname=github.com", "api", "graphql", "-f", "query=# a mutation\nquery { viewer { login } }"],
                     ["--hostname=github.com", "api", "graphql", "-f", "query=query mutation { viewer { login } }"]):
            with self.subTest(args):
                self.assertFalse(W.clear_read(args))
                self.assertTrue(W.clear_read(args, allow_fields_and_graphql=True))
                self.assertEqual(W.layer_command(args), ("", None))
        for args in (["-X", "POST", "api", COMMENTS], ["--hostname", "github.com", "api", COMMENTS, "-f", "body=x"], ["-X", "GET", "api", COMMENTS, "--input", "f"], ["-X", "GET", "api", "graphql"],
                     ["--hostname=github.com", "api", "graphql", "-f", 'query=query Read { search(query:"#123", type:ISSUE) { issueCount } } mutation Write { addComment(input:{}) { clientMutationId } }'],
                     ["--hostname=github.com", "api", "graphql", "-f", "query=# post\rmutation Write { addComment(input:{}) { clientMutationId } }"],
                     ["--hostname", "github.com", "api", "graphql?query=mutation", "-f", "query={ viewer { login } }"],
                     ["--hostname", "github.com", "api", "graphql", "-f", "query=   "],
                     ["-X", "GET", "api", "/graphql?query=x"], *(["-X", "GET", "api", spelled] for spelled in ("graphql/", "./graphql", "%67raphql", "%47raphql", "GraphQL#x", "HTTPS://api.github.com//graphql", "a/../api/graphql")),
                     ["-X", "GET", "api", "user", "more"], ["-X", "GET", "api", "api"], ["--frob", "x", "api", "user"], ["", "api", "user"],
                     ["--help", "--help=false", "api", COMMENTS, "-f", "body=x"]):
            with self.subTest(args):
                self.assertFalse(W.clear_read(args, allow_fields_and_graphql=True))
                self.assertEqual(W.layer_command(args), ("api", None))

    def test_the_layers_read_a_short_switch_with_a_value_as_its_long_form(self):
        for args, want in ((["-a=true"], [("approve", "true")]), (["-a=false"], [("approve", "false")]), (["--approve=false"], [("approve", "false")]), (["-a"], [("approve", None)]),
                           (["-ca=false"], [("comment", None), ("approve", "false")]), (["-b=x"], [("body", "x")])):
            with self.subTest(args):
                self.assertEqual(W.parse_flags(args, "pr", "review", True), (want, [], None, None))


class LeakCheck(Units):
    """The leak-guard check refuses a short switch with a value in a text command as a flag it does not know, and reads it in a `gh api` call."""

    def test_a_command_with_one_cannot_be_read_and_help_switched_off_can(self):
        for flag in ("-d=true", "-d=false", "-fd=true", "-w=false"):
            with self.subTest(flag):
                found, _, _, refusal, unparsed, _ = W.parse_text(["create", flag, "--body", BARE], "pr", "create")
                self.assertEqual((found, unparsed), ([], True))
                self.assertIn("argument 3 is a flag this wrapper does not know for `gh pr create`", refusal)
        found, _, _, refusal, unparsed, helped = W.parse_text(["create", "-h=false", "--draft=true", "--body", BARE], "pr", "create")
        self.assertEqual((found, refusal, unparsed, helped), ([("body", BARE, False)], None, False, False))

    def test_an_api_call_with_one_is_read(self):
        for flags in (["-i=true"], ["-i=false"], ["-h=false"], ["--include=true"]):
            self.assertEqual(W.parse_api([*flags, COMMENTS, "-f", "body=x"])[1:3] + W.parse_api([*flags, COMMENTS])[-2:], (COMMENTS, [(False, "body=x")], None, None), flags)


class FailedCheck(Units):
    def test_the_row_says_whether_a_marker_was_there_and_holds_no_text_of_the_call(self):
        for marker, want in ((AGENT, True), ({"CODEX_THREAD_ID": "x"}, True), ({}, False), ({"CLAUDECODE": ""}, False)):
            with self.subTest(marker), self.home(**marker):
                P.log_check_failed("agent-header", RuntimeError("cannot read SECRETWORD"), "pr comment")
                row = self.rows()[-1]
                self.assertRegex(row.pop("utc"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertEqual(row, {"rule": "agent-header", "outcome": "failed", "class": "pr comment", "kind": None, "pr": None, "who": None, "reason": "RuntimeError", "marker": want})
        self.assertEqual(len(self.rows()), 4)
        self.assertNotIn("SECRETWORD", (self.tmp / "state/gh-wrapper/policy.jsonl").read_text())

    def test_the_entry_layer_refuses_logs_a_failure_and_does_nothing_when_switched_off(self):
        class Broken:
            klass = "pr comment"

            @property
            def parsed(self):
                raise RuntimeError("SECRETWORD")

        bare = call("pr comment", ("body", BARE))
        with self.home(policy="off", **AGENT):
            C.before(bare)
            C.before(Broken())
        self.assertEqual(self.rows(), [])
        with self.home(**AGENT):
            self.assertRaises(Stop, C.before, bare)
            self.assertRaises(RuntimeError, C.before, Broken())
            C.before(call("pr view"))
        self.assertEqual([(r["outcome"], r["reason"], r["marker"]) for r in self.rows()], [("refused", "no-header", True), ("failed", "RuntimeError", True)])


class Header(Units):
    def test_an_agent_is_a_marker_that_is_set_and_not_empty(self):
        for name in ("CLAUDECODE", "CODEX_THREAD_ID", "CURSOR_AGENT", "PI_CODING_AGENT", "ANTIGRAVITY_AGENT"):
            self.assertTrue(H.marked({name: "1"}), name)
            self.assertFalse(H.marked({name: ""}), name)
        self.assertFalse(H.marked({"PATH": "/bin", "TERM": "xterm"}))

    def test_the_login_comes_from_gh_and_a_failed_or_empty_answer_is_an_error(self):
        gh = self.tmp / "gh"
        for script, says in (("echo me", None), ("echo not signed in >&2; exit 1", "not signed in"), ("exit 0", "gh printed no login")):
            gh.write_text('#!/bin/sh\n[ "$*" = "api user --jq .login" ] || exit 9\n%s\n' % script)
            gh.chmod(0o755)
            with self.subTest(script), self.home(PATH=str(self.tmp)):
                if says is None:
                    self.assertEqual(H.signed_in_login(), "me")
                else:
                    self.assertRaisesRegex(RuntimeError, says, H.signed_in_login)


class CommandTexts(Units):
    """The text `gh pr` and `gh issue` commands send."""

    def test_a_switch_is_on_alone_or_with_a_true_value_and_the_last_one_counts(self):
        for flags, want in (([], False), ([("web", None)], True), ([("web", "true")], True), ([("web", "false")], False), ([("web", None), ("web", "false")], False), ([("editor", None)], False)):
            self.assertIs(K.switched_on(flags, "web"), want, flags)

    def test_a_file_is_read_and_standard_input_a_pipe_and_a_missing_file_are_not(self):
        self.assertEqual(K.file_text("reply", self.file("a", GOOD)), GOOD)
        os.mkfifo(self.tmp / "pipe")
        for path in ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", str(self.tmp / "pipe")):
            self.assertIn("standard input or a pipe", self.unreadable("unreadable-text", "reply", K.file_text, "reply", path).sentence, path)
        self.assertIn("cannot be read", self.unreadable("unreadable-text", "reply", K.file_text, "reply", str(self.tmp / "gone")).sentence)

    def test_standard_input_by_name_is_not_read_even_when_it_is_a_file(self):
        kept = os.dup(0)
        self.addCleanup(os.close, kept)
        with open(self.file("in", GOOD)) as given:
            os.dup2(given.fileno(), 0)
            try:
                for path in ("/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
                    self.assertIn("standard input or a pipe", self.unreadable("unreadable-text", "reply", K.file_text, "reply", path).sentence, path)
            finally:
                os.dup2(kept, 0)

    def test_a_comment_sends_every_body_and_is_refused_without_one_or_from_an_editor(self):
        path = self.file("a", GOOD)
        self.assertEqual(K.comment_texts("reply", [("body", BARE), ("body-file", path)]), [("reply", BARE), ("reply", GOOD)])
        self.assertEqual(K.comment_texts("reply", [("edit-last", None), ("body", BARE)]), [("edit", BARE)])
        self.assertEqual(K.comment_texts("reply", [("delete-last", None)]), [])
        for flags in ([], [("editor", None), ("body", GOOD)], [("web", None), ("body", GOOD)]):
            self.unreadable("unreadable-text", "reply", K.comment_texts, "reply", flags)

    def test_only_an_approval_may_have_no_text(self):
        self.assertEqual(K.review_texts("review", [("approve", None)]), [])
        self.assertEqual(K.review_texts("review", [("approve", None), ("body", " ")]), [])
        self.assertEqual(K.review_texts("review", [("approve", None), ("body", BARE)]), [("review", BARE)])
        for flags in ([], [("comment", None)], [("request-changes", None)], [("approve", "false")]):
            self.unreadable("unreadable-text", "review", K.review_texts, "review", flags)

    def test_a_closing_note_counts_only_when_it_has_text(self):
        self.assertEqual(K.note_texts("note", [("comment", BARE), ("comment", " ")]), [("note", BARE)])
        self.assertEqual(K.note_texts("note", []), [])


class ApiTexts(Units):
    """The text a `gh api` call sends over REST."""

    def test_fields_the_query_string_and_input_files_are_read_as_gh_sends_them(self):
        flags = [("raw-field", "body=@x"), ("field", "file=@/a"), ("field", "a[b][]=1"), ("input", self.file("in", '{"body": "x"}'))]
        fields, query, inputs = K.sent_parts(flags, "p?body=y&z=")
        self.assertEqual((fields["body"], fields["file"].path, fields["a"], query, inputs), ("@x", "/a", {"b": {"": "1"}}, {"body": "y", "z": ""}, [{"body": "x"}]))
        self.assertEqual(K.sent_documents([], "p"), [])
        for text in ("[]", "not json"):
            self.unreadable("unreadable-text", "api", K.sent_parts, [("input", self.file("in", text))], "p")

    def test_every_body_a_call_gives_counts_and_a_value_that_is_no_text_is_empty(self):
        self.assertEqual(K.body_or_refuse("reply", [{"body": BARE}, {"x": 1}, {"body": 5}, {"body": K.FileValue(self.file("a", GOOD))}]), [("reply", BARE), ("reply", ""), ("reply", GOOD)])
        self.unreadable("unreadable-text", "reply", K.body_or_refuse, "reply", [{"body": None}])

    def test_a_review_without_a_main_text_passes_only_as_a_bare_approval_or_a_pending_review(self):
        self.assertEqual(K.api_review([{"event": "COMMENT", "body": BARE}]), [("review", BARE)])
        for documents in ([], [{"event": "APPROVE"}], [{"event": "approve", "body": " "}], [{"commit_id": "x"}]):
            self.assertEqual(K.api_review(documents), [], documents)
        for document in ({"event": "COMMENT"}, {"event": "REQUEST_CHANGES"}, {"event": "APPROVE", "comments": [{"body": GOOD}]}, {"threads": [{"body": GOOD}]}):
            self.unreadable("no-header", "review", K.api_review, [document])

    def test_a_path_is_read_as_github_routes_it(self):
        for endpoint in (COMMENTS, "/" + COMMENTS, "https://api.github.com/" + COMMENTS + "?x=1#y", "https://host/api/v3/" + COMMENTS, "repos/o/r//issues/./6/../5/comments/", "repos/o/r/issues/5/%63omments"):
            self.assertEqual(K.rest_path(endpoint), COMMENTS, endpoint)

    def test_each_comment_path_has_its_kind_and_other_paths_and_reads_send_none(self):
        flags = [("raw-field", "body=" + BARE)]
        for path, kind in (("issues/5/comments", "either-comment"), ("pulls/5/comments", "reply"), ("pulls/5/comments/7/replies", "reply"), ("issues/comments/7", "edit"), ("pulls/comments/7", "edit"),
                           ("pulls/5/reviews/7", "edit"), ("pulls/5/reviews", "review"), ("pulls/5/reviews/7/events", "review")):
            for repo in ("repos/o/r/", "repositories/9/", "REPOS/O/R/"):
                self.assertEqual(K.rest_posts("POST", repo + path, flags, repo + path), [(kind, BARE)], repo + path)
            for method in ("GET", "HEAD", "DELETE"):
                self.assertEqual(K.rest_posts(method, "repos/o/r/" + path, flags, ""), [], (method, path))
        for path in ("issues", "issues/5", "pulls/5", "labels", "commits/a/comments", "statuses/a"):
            self.assertEqual(K.rest_posts("POST", "repos/o/r/" + path, flags, ""), [], path)
        self.unreadable("unreadable-text", "either-comment", K.rest_posts, "POST", COMMENTS, [("input", "-")], COMMENTS)      # the kind of the path, so the advice fits


class GraphQL(Units):
    def test_selected_query_only_matches_unique_named_query(self):
        doc = 'query Read { viewer { login } } mutation Write { addComment(input: {body: "bare"}) { id } }'
        self.assertEqual(K.graphql_posts([("raw-field", "query=" + doc), ("raw-field", "operationName=Read")], "graphql"), [])
        r = K.Reader(doc)
        r.mutation_fields()
        self.assertEqual(r.ops, [("query", "Read"), ("mutation", "Write")])
        self.assertTrue(K._selected_query_only({"operationName": "Read"}, r))
        self.assertFalse(K._selected_query_only({"operationName": "Write"}, r))
        self.assertFalse(K._selected_query_only({}, r))
    def test_the_reader_gives_each_root_field_of_a_mutation_and_notes_a_query(self):
        for text, want, reads in (("{ viewer { login } }", [], True), ("query Q { a }", [], True), ('mutation { x: addComment(input: {body: "b", n: null, l: [1, two]}) { id } }',
                                   [("addComment", {"input": {"body": "b", "n": None, "l": ["1", "two"]}})], False),
                                  ("mutation M($i: I! = {a: 1}) @d(x: 1) { a @skip(if: true) b } # end", [("a", {}), ("b", {})], False), ("fragment F on T { a } mutation { b }", [("b", {})], False),
                                  ("query Q { a } mutation M { b }", [("b", {})], True)):
            with self.subTest(text):
                reader = K.Reader(text)
                self.assertEqual((reader.mutation_fields(), reader.reads), (want, reads))
        for text in ("mutation { ...F }", "mutation { a(b: 1, b: 2) }", "mutation { a", "mutation { a(b: }) }", "mutation", "mutation { a ; b }", "mutation { a(x: (]) }"):
            with self.subTest(text), self.assertRaises(ValueError):
                K.Reader(text).mutation_fields()

    def test_a_variable_gets_its_value_and_an_unknown_one_stays_unknown(self):
        self.assertEqual(K.filled({"input": {"body": K.Variable("b"), "x": "1"}}, {"b": BARE}), {"input": {"body": BARE, "x": "1"}})
        self.assertIs(K.filled(K.Variable("b"), {}), K.UNKNOWN)

    def test_the_variables_come_from_where_gh_puts_them(self):
        fields = [("raw-field", "query=q"), ("raw-field", "b=x")]
        self.assertEqual(K.graphql_sent(fields, "graphql"), [({"query": "q", "b": "x"}, {"b": "x"})])
        self.assertEqual(K.graphql_sent(fields + [("raw-field", "variables[b]=y")], "/graphql"), [({"query": "q", "b": "x", "variables": {"b": "y"}}, {"b": "y"})])
        self.assertEqual(K.graphql_sent([("input", self.file("in", '{"query": "q", "variables": {"b": "z"}}'))], "graphql"), [({"query": "q", "variables": {"b": "z"}}, {"b": "z"})])

    def posts(self, query, *flags):
        return K.graphql_posts([("raw-field", "query=" + query), *flags], "graphql")

    def test_a_document_sends_the_text_of_its_comment_mutations(self):
        for name, kind in K.MUTATIONS.items():
            self.assertEqual(self.posts("mutation { %s(input: {body: $b}) { id } }" % name, ("raw-field", "b=" + BARE)), [(kind, BARE)], name)
        for query in ("{ viewer { login } }", "mutation { resolveReviewThread(input: {threadId: 1}) { id } }"):
            self.assertEqual(self.posts(query), [], query)
        self.assertEqual(K.graphql_posts([], "graphql"), [])

    def test_a_document_that_cannot_be_told_or_is_given_twice_is_refused(self):
        for query in (" ", "mutation { ...F }", "mutation {"):
            self.unreadable("unreadable-call", "api", self.posts, query)
        self.unreadable("unreadable-call", "api", K.graphql_posts, [("field", "query=@-")], "graphql")
        twice = [("raw-field", 'query=mutation { addComment(input: {body: "x"}) { id } }')]
        self.unreadable("unreadable-call", "api", K.graphql_posts, twice, "graphql?query=q")

    def test_a_query_next_to_a_comment_without_the_header_is_told_to_go_in_its_own_call(self):
        both, says = "query Q { a } mutation M { addComment(input: {body: $b}) { id } }", "send the query in its own call"
        self.assertIn(says, self.unreadable("no-header", "either-comment", self.posts, both, ("raw-field", "b=" + BARE)).sentence)
        self.assertIn(says, self.unreadable("unreadable-text", "either-comment", self.posts, both).sentence)
        self.assertEqual(self.posts(both, ("raw-field", "b=" + GOOD)), [("either-comment", GOOD)])

    def test_a_mutation_whose_text_is_not_shown_is_refused(self):
        for sent in (K.UNKNOWN, "x", {"body": K.UNKNOWN}, {"body": {}}, {"body": []}, {}):
            self.unreadable("unreadable-text", "reply", K.mutation_posts, "reply", sent)
        self.assertEqual(K.mutation_posts("review", {"event": "APPROVE"}), [])
        for name in ("event", "comments", "threads"):
            self.unreadable("unreadable-text", "review", K.mutation_posts, "review", {name: K.UNKNOWN})


class Ruling(Units):
    def test_posts_reads_a_covered_call_by_its_command_and_nothing_else(self):
        self.assertEqual(K.posts(call("pr comment", ("body", BARE))), [("reply", BARE)])
        self.assertEqual(K.posts(call("api POST", ("raw-field", "body=" + BARE), at=[COMMENTS])), [("either-comment", BARE)])
        self.assertEqual(K.posts(call("api POST", ("raw-field", 'query=mutation { addComment(input: {body: "x"}) { id } }'), at=["graphql"])), [("either-comment", "x")])
        for quiet in (call("pr view"), unread("pr view"), call("pr comment", ("help", None)), call("api GET", at=[COMMENTS]), call("api POST")):
            self.assertEqual(K.posts(quiet), [], quiet)

    def test_a_covered_call_that_could_not_be_parsed_says_to_put_the_command_first(self):
        for command, (kind, _) in K.COMMANDS.items():
            self.assertIn("Put `%s` right after `gh`" % command, self.unreadable("unreadable-call", kind, K.posts, unread(command)).sentence)
        self.assertIn("Put `api` right after `gh`", self.unreadable("unreadable-call", "api", K.posts, unread("api")).sentence)

    def test_the_ruling_depends_on_the_header_and_only_an_agents_call_is_refused(self):
        for made, agent, other in ((call("pr comment", ("body", GOOD)), ("allowed", "header"), ("allowed", "header")), (call("pr comment", ("body", BARE)), ("refused", "no-header"), ("allowed", "no-marker")),
                                   (call("pr comment", ("body", GOOD), ("body", BARE)), ("refused", "no-header"), ("allowed", "no-marker")),
                                   (call("pr comment"), ("refused", "unreadable-text"), ("allowed", "no-marker")), (unread("pr comment"), ("refused", "unreadable-call"), ("allowed", "no-marker"))):
            with self.subTest(made):
                self.assertEqual((K.judge(made, True)[:2], K.judge(made, False)[:2]), (agent, other))
        self.assertIsNone(K.judge(call("pr view"), True))

    def test_an_approval_with_an_empty_list_of_line_comments_has_no_text(self):
        reviews, approve = "repos/o/r/pulls/5/reviews", ("raw-field", "event=APPROVE")
        self.assertEqual(K.posts(call("api POST", approve, ("field", "comments[]"), at=[reviews])), [])
        self.unreadable("no-header", "review", K.posts, call("api POST", approve, ("field", "comments[][body]=x"), at=[reviews]))

    def test_the_advice_names_the_reply_tool_only_where_it_can_send_the_text(self):
        for kind, tool, header in (("reply", True, False), ("either-comment", True, True), ("issue-comment", False, True), ("edit", False, True), ("review", False, True), ("note", False, True), ("api", False, True)):
            said = K.advice(kind, kind in ("api", "either-comment"))
            self.assertEqual(("pr-thread-reply --repo" in said, "Agent-assisted reply for @LOGIN" in said and "gh api user --jq .login" in said), (tool, header), kind)
        self.assertIn("--comment", K.advice("note", False))
        self.assertIn("--body-file", K.advice("review", False))
        self.assertIn("body=@FILE", K.advice("edit", True))

    def test_before_refuses_and_logs_a_covered_call_and_never_shows_its_text(self):
        with self.home():
            with self.assertRaises(Stop) as caught:
                K.before(call("pr comment", ("body", BARE)), "agent-header", environ={**os.environ, **AGENT})
            K.before(call("pr comment", ("body", BARE)), "agent-header", environ=dict(os.environ))
            K.before(call("pr view"), "agent-header", environ={**os.environ, **AGENT})
        self.assertEqual(caught.exception.rc, 1)
        self.assertIn("gh-wrapper: refused `gh pr comment`: its text does not start with the agent-written header", caught.exception.message)
        self.assertNotIn("SECRETWORD", caught.exception.message + json.dumps(self.rows()))
        self.assertEqual([(r["outcome"], r["reason"], r["marker"]) for r in self.rows()], [("refused", "no-header", True), ("allowed", "no-marker", False)])


class PrivateWordHelpers(Units):
    """Pure helpers for finding review inline texts and target repositories."""

    def test_filled_deep_resolves_variables_inside_lists_and_dicts(self):
        got = K._filled_deep({"input": {"comments": [{"body": K.Variable("c")}, {"body": K.Variable("missing")}]}}, {"c": "hi"})
        self.assertEqual(got, {"input": {"comments": [{"body": "hi"}, {"body": K.UNKNOWN}]}})

    def test_review_inline_texts_reads_json_and_repeated_fields_and_refuses_unknown(self):
        self.assertEqual(K._review_inline_texts([{"comments": [{"body": "a"}], "threads": [{"body": "b"}]}]), ["a", "b"])
        self.assertEqual(K._review_inline_texts([{"threads": {"path": "a.py", "body": "single"}}]), ["single"])
        self.assertEqual(K._review_inline_texts([{"comments": K.FileValue(self.file("c.json", '[{"body": "from-file"}]'))}]), ["from-file"])
        self.unreadable("unreadable-text", "review", K._review_inline_texts, [{"comments": K.FileValue(self.file("bad.json", "not json"))}])
        fields, _, _ = K._sent_parts_multi([("raw-field", "input[threads][][body]=first"), ("raw-field", "input[threads][][body]=second"),
                                            ("field", "input[comments][][body]=@" + self.file("t", "third"))], "graphql")
        self.assertEqual(K._review_inline_texts([fields["input"]]), ["third", "first", "second"])
        for ph in ("hi {repo}", "hi :repo", "HEAD:branch", ":owner", ":repoの変更"):
            ph_fields, _, _ = K._sent_parts_multi([("field", "body=" + ph)], "repos/o/r/issues/5/comments")
            self.assertIsInstance(ph_fields["body"], K.PlaceholderValue, ph)
            self.unreadable("unreadable-text", "api", K._text_value, "api", ph_fields["body"])
        _, q_raw_ph, _ = K._sent_parts_multi([], "repos/o/r/issues/5/comments?body=:repo%5Fdocs")
        self.assertIsInstance(q_raw_ph["body"], K.PlaceholderValue)
        _, q_encoded_lit, _ = K._sent_parts_multi([], "repos/o/r/issues/5/comments?body=%7Brepo%7D")
        self.assertEqual(q_encoded_lit["body"], "{repo}")
        self.assertEqual(K._parse_discussion_comment(["--body", "--help", "discussion", "comment", "12"]), ([("body", "--help")], ["12"]))
        self.assertEqual(K._parse_discussion_comment(["--help", "discussion", "comment", "12", "--help=false"]), ([("help", None), ("help", "false")], ["12"]))
        self.assertEqual(K._parse_discussion_comment(["-F", "d.md", "discussion", "comment", "12", "--help"]), ([("body-file", "d.md"), ("help", None)], ["12"]))
        self.assertEqual(K._parse_discussion_comment(["-F", "d.md", "discussion", "comment", "12", "-h", "--web"]), ([("help", None)], ["12"]))
        self.assertIsNone(K._parse_discussion_comment(["discussion", "-h", "comment", "12", "--web"]))
        self.assertEqual(K._parse_discussion_comment(["discussion", "--edit", "DC_abc", "comment", "--body", "hi"]), ([("edit", None), ("body", "hi")], ["DC_abc"]))
        self.assertEqual(K._parse_discussion_comment(["--edit", "DC_abc", "discussion", "comment", "--body", "hi"]), ([("edit", None), ("body", "hi")], ["DC_abc"]))
        self.assertEqual(K._parse_discussion_comment(["--frobnicate", "x", "discussion", "comment", "12"]), (None, None))
        self.assertIsNone(K._parse_discussion_comment(["--frobnicate", "pr", "view", "12"]))
        self.assertIsNone(K._parse_discussion_comment(["discussion", "view", "comment"]))
        for bad in ({"comments": K.UNKNOWN}, {"comments": [K.UNKNOWN]}, {"comments": [{"body": K.UNKNOWN}]}, {"threads": [{"body": []}]}):
            self.unreadable("unreadable-text", "review", K._review_inline_texts, [bad])

    def test_node_repo_and_host_matching(self):
        self.assertEqual(K._node_repo({"data": {"node": {"repository": {"nameWithOwner": "o/r"}}}}), "o/r")
        self.assertEqual(K._node_repo({"data": {"node": {"discussion": {"repository": {"nameWithOwner": "o/r"}}}}}), "o/r")
        for bad in (None, {}, {"data": None}, {"data": {"node": None}}, {"data": {"node": {"repository": None}}}, {"data": {"node": {"repository": {"nameWithOwner": "bad"}}}}):
            self.assertEqual(K._node_repo(bad), K.UNKNOWN_REPO, bad)
        self.assertTrue(K._same_host("github.com", {}))
        self.assertTrue(K._same_host("api.github.com", {}))
        self.assertFalse(K._same_host("ghe.example", {}))
        self.assertTrue(K._same_host("ghe.example", {"GH_HOST": "ghe.example"}))
        self.assertEqual(K._endpoint_host("https://api.github.com/repos/o/r/issues/5/comments", [], {}), "github.com")
        self.assertEqual(K._endpoint_host("repos/o/r/issues/5/comments", [("hostname", "ghe.example")], {}), "ghe.example")

    def test_snapshot_value_flag_tables_match_the_wrapper(self):
        cli_longs, cli_shorts = set(), {}
        for cmd in (("pr", "comment"), ("issue", "comment"), ("pr", "review")):
            longs, shorts = W.flag_table(*cmd)
            cli_longs |= {k for k, takes in longs.items() if takes}
            cli_shorts.update({s: l for s, l in shorts.items() if longs[l]})
        self.assertEqual(K._CLI_VALUE_FLAGS, cli_longs)
        self.assertEqual(K._CLI_VALUE_SHORTS, cli_shorts)
        api_longs, api_shorts = W.flag_table("api", "")
        self.assertEqual(K._API_VALUE_FLAGS, {k for k, takes in api_longs.items() if takes})
        self.assertEqual(K._API_VALUE_SHORTS, {s: l for s, l in api_shorts.items() if api_longs[l]})


if __name__ == "__main__":
    unittest.main()
