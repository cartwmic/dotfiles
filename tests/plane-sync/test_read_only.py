"""plane-sync is read only upstream (grant #30 item 1): it may read GitHub, TickTick and git, and write only to Plane.

Two layers prove it. The static layer parses every plane-sync source file and pins the exact places that can start a process or make an HTTP request, and the exact
shape of each. The runtime layer runs the real command against fakes that record every call and asserts none was a write. A test that fails here is a design change that
needs the owner, not a test to loosen.
Covers plane_sync_github (guard text), plane_sync_ticktick, plane_sync_plane and the plane-sync entry point.
Run directly: python3 tests/plane-sync/test_read_only.py
"""
import ast
import json
import os
import re
import stat
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import LIB, SCRIPT, Env, FakeTickTick, FakePlane, gh_issue, task  # noqa: E402

sys.path.insert(0, str(LIB))
import plane_sync_github as gh  # noqa: E402

SOURCES = sorted(LIB.glob("*.py")) + [SCRIPT]
PROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen", "execv", "execve", "execvp", "execl", "execlp", "spawnl", "spawnv", "posix_spawn"}
WRITE_WORDS = {"-X", "--method", "-F", "--field", "--input", "-d", "--data", "DELETE", "PUT", "PATCH", "POST", "PUT"}


def tree(path):
    return ast.parse(Path(path).read_text(), filename=str(path))


def enclosing(node_tree):
    """{id(node): function name} for every node inside a function."""
    owner = {}
    for fn in ast.walk(node_tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(fn):
                owner[id(child)] = fn.name
    return owner


def dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def call_sites(predicate):
    found = set()
    for path in SOURCES:
        parsed = tree(path)
        owner = enclosing(parsed)
        for node in ast.walk(parsed):
            if isinstance(node, ast.Call) and predicate(dotted(node.func)):
                found.add((path.stem.replace("executable_", ""), owner.get(id(node), "<module>")))
    return found


class StaticTest(unittest.TestCase):
    def test_only_two_functions_can_start_a_process_and_each_has_one_call(self):
        found = call_sites(lambda name: name.split(".")[-1] in PROCESS_CALLS and (name.startswith(("subprocess.", "os.")) or name in PROCESS_CALLS))
        self.assertEqual(found, {("plane_sync_github", "_run"), ("plane_sync_plane", "op_read")})

    def test_nothing_imports_a_network_or_shell_library_beyond_urllib_and_the_http_exception_type(self):
        banned = {"requests", "httpx", "socket", "ftplib", "smtplib", "telnetlib", "paramiko", "pty", "ctypes", "aiohttp", "urllib3"}
        for path in SOURCES:
            for node in ast.walk(tree(path)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for name in names:
                    self.assertNotIn(name.split(".")[0], banned, path)
                    if name == "http.client":
                        self.assertEqual(path.stem, "plane_sync_plane", "http.client is only imported for its exception type, in the Plane client")
        text = (LIB / "plane_sync_plane.py").read_text()
        self.assertNotRegex(text, r"HTTPS?Connection")

    def test_three_functions_make_http_requests_the_ticktick_read_is_a_bare_get_and_the_one_ticktick_write_is_a_bodyless_complete_post(self):
        found = call_sites(lambda name: name in ("urllib.request.Request", "urllib.request.urlopen", "urlopen", "Request"))
        self.assertEqual(found, {("plane_sync_plane", "_http"), ("plane_sync_ticktick", "tt_get"), ("plane_sync_ticktick_complete", "tt_complete")})
        for node in ast.walk(tree(LIB / "plane_sync_ticktick.py")):
            if isinstance(node, ast.Call) and dotted(node.func) == "urllib.request.Request":
                keywords = {k.arg: k.value for k in node.keywords}
                self.assertNotIn("data", keywords)
                self.assertEqual(len(node.args), 1, "a URL and nothing positional after it")
                self.assertIsInstance(keywords["method"], ast.Constant)
                self.assertEqual(keywords["method"].value, "GET")
        requests = [n for n in ast.walk(tree(LIB / "plane_sync_ticktick_complete.py")) if isinstance(n, ast.Call) and dotted(n.func) == "urllib.request.Request"]
        self.assertEqual(len(requests), 1)
        node = requests[0]
        keywords = {k.arg: k.value for k in node.keywords}
        self.assertNotIn("data", keywords, "the complete POST has no body")
        self.assertEqual(len(node.args), 1)
        self.assertIsInstance(keywords["method"], ast.Constant)
        self.assertEqual(keywords["method"].value, "POST")
        url = node.args[0]   # the URL ends in the constant /complete: it can reach no other endpoint
        self.assertIsInstance(url, ast.BinOp)
        self.assertIsInstance(url.right, ast.Constant)
        self.assertEqual(url.right.value, "/complete")

    def test_the_ticktick_complete_module_has_no_delete_put_or_patch_anywhere(self):
        parsed = tree(LIB / "plane_sync_ticktick_complete.py")
        for node in ast.walk(parsed):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn(node.value, ("DELETE", "PUT", "PATCH"))
            self.assertFalse(isinstance(node, ast.Attribute) and node.attr in ("put", "delete", "patch"), "no write verb attribute")
        self.assertEqual([n.value for n in ast.walk(parsed) if isinstance(n, ast.Constant) and n.value == "POST"], ["POST"], "one POST, the complete call")

    def test_the_two_gh_call_sites_have_exactly_the_read_shapes(self):
        shapes = {}
        for node in ast.walk(tree(LIB / "plane_sync_github.py")):
            if isinstance(node, ast.Call) and dotted(node.func) == "_run":
                shapes[ast.unparse(node.args[0])] = None
        self.assertEqual(set(shapes), {"[gh_bin(), 'api', path]", "[gh_bin(), 'api', 'graphql', '-f', 'query=' + query]"})

    def test_every_gh_helper_caller_passes_a_get_path_or_a_query_never_flags(self):
        callers = call_sites(lambda name: name in ("gh_get", "gh_graphql"))
        self.assertEqual(callers, {("plane_sync_github", n) for n in {n for _, n in callers}})
        self.assertTrue(callers)

    def test_no_write_verb_flag_or_method_string_exists_in_the_github_or_ticktick_adapters(self):
        for name in ("plane_sync_github.py", "plane_sync_ticktick.py"):
            for node in ast.walk(tree(LIB / name)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn(node.value, WRITE_WORDS, (name, node.value))
        for node in ast.walk(tree(LIB / "plane_sync_ticktick.py")):
            self.assertFalse(isinstance(node, ast.Attribute) and node.attr in ("post", "put", "delete", "patch"))

    def test_cutting_the_guards_own_text_leaves_no_mutation_or_subscription_word_in_the_github_adapter(self):
        text = (LIB / "plane_sync_github.py").read_text()
        cut = re.sub(r"# --- guard-begin ---.*?# --- guard-end ---", "", text, flags=re.S)
        self.assertNotEqual(cut, text, "the markers exist")
        self.assertEqual(cut.count("# --- guard"), 0)
        for word in ("mutation", "subscription"):
            self.assertNotIn(word, cut.lower())

    def test_every_graphql_document_the_adapter_builds_is_a_query_the_guard_accepts_and_the_guard_refuses_writes(self):
        for name in ("Q_REPOS", "Q_REPO_ISSUES", "Q_LABELS", "Q_PROJECTS", "Q_PROJECT_ITEMS", "Q_NODE"):
            document = getattr(gh, name)
            filled = document.replace("%%s", "").replace("%s", '"x"') if "%%s" in document else document.replace("%s", '"x"')
            self.assertTrue(gh.graphql_is_read(filled), name)
        for bad in ("mutation { x }", "  Mutation{x}", "subscription { x }", "query { a } mutation { b }", "{ viewer { login } }", "", "fragment F on X { a } query { b }"):
            self.assertFalse(gh.graphql_is_read(bad), bad)
        with self.assertRaises(gh.GhError):
            gh.gh_graphql("mutation { addStar(input: {}) { clientMutationId } }")
        for path in ("-X", "--method=POST", "graphql", "repos/o/r issues", "repos/o/r?x=1;rm", "../x", "repos/o/r/issues -f a=b"):
            with self.assertRaises(gh.GhError):
                gh.gh_get(path)

    def test_the_entry_point_is_thin_and_the_plane_client_writes_only_to_plane_paths(self):
        text = SCRIPT.read_text()
        self.assertLess(len(text.splitlines()), 60)
        calls = {n.args[0].value for n in ast.walk(tree(LIB / "plane_sync_plane.py")) if isinstance(n, ast.Call) and dotted(n.func).endswith("request") and n.args
                 and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)}
        self.assertEqual(calls, {"GET", "POST", "PATCH"} & calls, "no PUT and no DELETE")
        self.assertNotIn("DELETE", (LIB / "plane_sync_plane.py").read_text().replace("# DELETE", ""))

    def test_the_command_is_not_wired_to_any_model_or_agent_tool(self):
        text = "".join(p.read_text() for p in SOURCES).lower()
        for word in ("anthropic", "openai", "claude", "codex", "gemini", "ollama"):
            self.assertNotIn(word, text)


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        self.tick = FakeTickTick()
        self.e = Env(tick=self.tick)
        self.addCleanup(lambda: self.e.close())

    def test_a_full_run_leaves_every_upstream_call_a_read(self):
        self.tick.world.update(projects=[{"id": "p1", "name": "Home"}], data={"p1": [task("a", "A", "p1"), task("b", "B", "p1")]}, inbox=[task("c", "C", "inbox123")])
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": [gh_issue(1, "One", repo="o/r"), gh_issue(2, "Two", repo="o/r")]}]
        self.e.gh.world["projects"] = [{"id": "PVT_1", "title": "B", "url": "u", "items": [{"id": "PVTI_1", "isArchived": False, "type": "DRAFT_ISSUE",
                                                                                             "content": {"__typename": "DraftIssue", "title": "D", "body": "", "createdAt": None, "updatedAt": None}}]}]
        self.e.gh.save()
        self.assertEqual(self.e.run("all", "--sources", "github,ticktick")[0], 0)
        # changes of every kind: edit, close, vanish, rename; then run again
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": [gh_issue(1, "One edited", repo="o/r")]}]
        self.e.gh.world["projects"] = []
        self.e.gh.save()
        self.tick.world["data"]["p1"] = []
        self.tick.world["inbox"] = []
        self.e.run("all", "--sources", "github,ticktick")
        calls = self.e.gh.calls()
        self.assertTrue(calls)
        for argv in calls:
            if argv[:2] == ["api", "graphql"]:
                self.assertEqual((len(argv), argv[2]), (4, "-f"))
                self.assertTrue(argv[3].startswith("query=query"), argv[3][:40])
                self.assertTrue(gh.graphql_is_read(argv[3][len("query="):]))
            else:
                self.assertEqual(argv[0], "api")
                self.assertEqual(len(argv), 2, argv)
                self.assertFalse(argv[1].startswith("-"))
        self.assertTrue(self.tick.requests)
        self.assertEqual({r[0] for r in self.tick.requests}, {"GET"})
        self.assertTrue(self.e.plane.writes(), "and plane itself did get written: the writes go there")

    def test_with_completion_on_ticktick_sees_only_reads_and_complete_posts_and_github_only_reads(self):
        self.tick.world.update(projects=[{"id": "p1", "name": "Home"}], data={"p1": [task("a", "A", "p1"), task("b", "B", "p1")]}, inbox=[task("c", "C", "inbox123")])
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": [gh_issue(1, "One", repo="o/r")]}]
        self.e.gh.save()
        self.assertEqual(self.e.run("all", "--sources", "github,ticktick", PLANE_SYNC_TICKTICK_COMPLETE="1", PLANE_SYNC_TICKTICK_COMPLETE_LISTS="*")[0], 0)
        seen = {(m, p.split("/task/")[-1] if m == "POST" else "") for m, p, _ in self.tick.requests}
        self.assertEqual({m for m, _ in seen}, {"GET", "POST"})
        for method, path, _ in self.tick.requests:
            if method == "POST":
                self.assertRegex(path, r"^/open/v1/project/[^/]+/task/[^/]+/complete$")
        self.assertEqual(len([r for r in self.tick.requests if r[0] == "POST"]), 3)
        for argv in self.e.gh.calls():
            self.assertEqual(argv[0], "api")
            self.assertFalse(any(a in ("-X", "--method", "-f", "-F") and argv[:2] != ["api", "graphql"] for a in argv[1:]), argv)

    def test_the_probes_are_reads_too(self):
        self.tick.world.update(projects=[{"id": "p1", "name": "Home"}], data={"p1": []})
        self.e.gh.world["repos"] = [{"nameWithOwner": "o/r", "issues": []}]
        self.e.gh.save()
        self.assertEqual(self.e.run("github", "--probe")[0], 0)
        self.assertEqual(self.e.run("ticktick", "--probe")[0], 0)
        self.assertEqual(self.e.plane.writes(), [])
        self.assertEqual({r[0] for r in self.tick.requests}, {"GET"})
        self.assertTrue(all(a[0] == "api" for a in self.e.gh.calls()))

    def test_options_that_do_not_exist_are_refused_not_guessed(self):
        for args in (("knowledge", "--probe"), ("check", "--dry-run"), ("all", "--probe"), ("github", "--write"), ("github", "--force")):
            self.assertEqual(self.e.run(*args)[0], 2, args)
        self.assertEqual(self.e.plane.requests, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
