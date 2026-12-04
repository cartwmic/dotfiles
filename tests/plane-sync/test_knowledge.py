"""plane-sync knowledge (plane_sync_knowledge): the docs of origin/main mirrored as Pages of the AGENT project through a stub `plane-page`, against a real temp git repo.

Run directly: python3 tests/plane-sync/test_knowledge.py
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import LIB, Env  # noqa: E402

sys.path.insert(0, str(LIB))
import plane_sync_knowledge as kb  # noqa: E402
import plane_sync_plane as plane_mod  # noqa: E402

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")

STUB = '''#!%s
import json, os, sys
log = open(os.environ["PAGE_LOG"], "a")
log.write(json.dumps(sys.argv[1:]) + "\\n")
log.close()
if os.environ.get("PAGE_FAIL"):
    sys.exit(1)
state_path = os.environ["PAGE_STATE"]
pages = json.load(open(state_path)) if os.path.exists(state_path) else []
cmd, args = sys.argv[1], sys.argv[2:]
def opt(name):
    return args[args.index(name) + 1] if name in args else None
if cmd == "list":
    print(json.dumps(pages))
elif cmd == "create":
    pages.append({"id": "pg-%%d" %% (len(pages) + 1), "name": opt("--name"), "body": open(opt("--file")).read()})
    json.dump(pages, open(state_path, "w")); print("{}")
elif cmd == "update":
    page = next(p for p in pages if p["id"] == args[2])
    page["name"] = opt("--name")
    if opt("--file"):
        page["body"] = open(opt("--file")).read()
    json.dump(pages, open(state_path, "w")); print("{}")
else:
    sys.exit(2)
''' % sys.executable


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=GIT_ENV, check=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.e = Env(gh=False)
        self.addCleanup(lambda: self.e.close())
        d = self.e.dir
        self.origin, self.clone = d / "origin.git", d / "clone"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)], check=True, capture_output=True, env=GIT_ENV)
        subprocess.run(["git", "clone", str(self.origin), str(self.clone)], check=True, capture_output=True, env=GIT_ENV)
        git(self.clone, "checkout", "-b", "main")
        self.write("docs/a.md", "# A\n")
        self.write("docs/plans/p.md", "# plan\n")
        self.write("AGENTS.md", "# agents\n")
        self.write("README.md", "# readme\n")
        self.write("src/not-a-doc.md", "ignored\n")
        self.write("dot_local/share/agent-harness/seats/builder.md", "# builder\n")
        self.push("first")
        self.stub = d / "plane-page"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.page_log, self.page_state = d / "page-log", d / "page-state.json"
        self.env = {"PLANE_SYNC_SOURCE_DIR": str(self.clone), "PLANE_SYNC_PLANE_PAGE_BIN": str(self.stub), "PAGE_LOG": str(self.page_log), "PAGE_STATE": str(self.page_state),
                    "PLANE_SYNC_QMD_INDEX": str(d / "qmd.yml")}

    def write(self, path, text):
        target = self.clone / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def push(self, message):
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", message)
        git(self.clone, "push", "-q", "origin", "HEAD:main")

    def run_kb(self, *args, **env):
        return self.e.run("knowledge", *args, **dict(self.env, **env))

    def calls(self):
        return [json.loads(l) for l in self.page_log.read_text().splitlines()] if self.page_log.exists() else []

    def pages(self):
        return json.loads(self.page_state.read_text()) if self.page_state.exists() else []

    def names(self):
        return sorted(p["name"] for p in self.pages())


class SyncTest(Base):
    def test_docs_of_origin_main_become_titled_pages_and_other_files_are_ignored(self):
        code, out, _ = self.run_kb()
        self.assertEqual(code, 0, out)
        paths = sorted(kb.TITLE.match(n).group(2) for n in self.names())
        self.assertEqual(paths, ["AGENTS.md", "README.md", "docs/a.md", "docs/plans/p.md", "dot_local/share/agent-harness/seats/builder.md"])
        self.assertTrue(all(n.startswith("kb: ") and n.endswith("]") for n in self.names()))
        self.assertEqual(self.e.last()["origin_main_sha"], git(self.clone, "rev-parse", "origin/main").strip())
        self.assertEqual(self.e.last()["counts"]["created"], 5)

    def test_an_unchanged_run_is_one_plane_page_call_and_no_write(self):
        self.run_kb()
        self.page_log.unlink()
        code, _, _ = self.run_kb()
        self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in self.calls()], ["list"])
        self.assertEqual(self.e.last()["counts"]["unchanged"], 5)

    def test_a_changed_doc_updates_its_page_with_a_new_hash_in_the_title_and_no_new_page(self):
        self.run_kb()
        before = {kb.TITLE.match(p["name"]).group(2): p for p in self.pages()}
        self.write("docs/a.md", "# A changed\n")
        self.push("edit")
        self.page_log.unlink()
        self.run_kb()
        after = {kb.TITLE.match(p["name"]).group(2): p for p in self.pages()}
        self.assertEqual(len(after), 5)
        self.assertEqual(after["docs/a.md"]["id"], before["docs/a.md"]["id"])
        self.assertNotEqual(after["docs/a.md"]["name"], before["docs/a.md"]["name"])
        self.assertEqual(after["docs/a.md"]["body"], "# A changed\n")
        self.assertEqual([c[0] for c in self.calls()], ["list", "update"])

    def test_a_removed_doc_is_prefixed_gone_never_deleted_and_not_touched_again(self):
        self.run_kb()
        git(self.clone, "rm", "-q", "docs/a.md")
        self.push("remove")
        self.run_kb()
        self.assertIn("[gone] ", " ".join(self.names()))
        self.assertEqual(len(self.pages()), 5)
        self.assertEqual(self.e.last()["counts"]["gone"], 1)
        self.page_log.unlink()
        self.run_kb()
        self.assertEqual([c[0] for c in self.calls()], ["list"])

    def test_a_doc_that_returns_updates_its_gone_page_instead_of_making_a_second(self):
        self.run_kb()
        git(self.clone, "rm", "-q", "docs/a.md")
        self.push("remove")
        self.run_kb()
        self.write("docs/a.md", "# A\n")
        self.push("back")
        self.run_kb()
        self.assertEqual(len(self.pages()), 5)
        self.assertFalse(any(n.startswith("[gone]") for n in self.names()))

    def test_the_working_tree_and_the_checked_out_branch_do_not_matter_only_origin_main(self):
        git(self.clone, "checkout", "-q", "-b", "feature")
        self.write("docs/a.md", "# DIRTY WORK\n")
        self.write("docs/new-only-here.md", "# new\n")
        self.run_kb()
        bodies = {p["name"]: p["body"] for p in self.pages()}
        self.assertNotIn("# DIRTY WORK\n", bodies.values())
        self.assertFalse(any("new-only-here" in n for n in bodies))
        self.assertEqual(git(self.clone, "status", "--porcelain").count("docs/a.md"), 1, "the clone was left as it was")

    def test_a_dry_run_makes_the_list_call_only(self):
        code, _, _ = self.run_kb("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in self.calls()], ["list"])
        self.assertEqual(self.e.last()["counts"]["created"], 5)

    def test_the_qmd_collections_page_is_made_when_the_index_exists_and_a_warning_counts_when_it_does_not(self):
        self.run_kb()
        self.assertEqual(self.e.last()["counts"]["warnings"], 1)
        Path(self.env["PLANE_SYNC_QMD_INDEX"]).write_text("collections: [a]\n")
        self.run_kb()
        self.assertIn("kb: qmd collections", [n.rsplit(" [", 1)[0] for n in self.names()])
        self.assertEqual(self.e.last()["counts"]["warnings"], 0)

    def test_a_failing_plane_page_fails_the_part_with_its_error_class(self):
        code, _, _ = self.run_kb(PAGE_FAIL="1")
        self.assertEqual(code, 1)
        self.assertEqual((self.e.last()["outcome"], self.e.last()["error_class"]), ("failed", "plane-page-failed"))

    def test_a_missing_source_or_missing_origin_main_is_a_named_failure(self):
        code, _, _ = self.run_kb(PLANE_SYNC_SOURCE_DIR=str(self.e.dir / "nope"))
        self.assertEqual((code, self.e.last()["error_class"]), (1, "source-missing"))
        bare = self.e.dir / "empty"
        subprocess.run(["git", "init", "-q", str(bare)], check=True, env=GIT_ENV)
        code, _, _ = self.run_kb(PLANE_SYNC_SOURCE_DIR=str(bare))
        self.assertEqual((code, self.e.last()["error_class"]), (1, "origin-missing"))


class FetchFailureTest(Base):
    def test_a_failed_fetch_is_a_warning_and_the_run_goes_on_from_the_last_fetched_commit_until_the_third_in_a_row(self):
        self.run_kb()
        git(self.clone, "remote", "set-url", "origin", str(self.e.dir / "gone.git"))
        self.write("docs/a.md", "# never fetched\n")
        outcomes = []
        for _ in range(3):
            code, _, _ = self.run_kb()
            line = self.e.last()
            outcomes.append((code, line["outcome"], line["fetch_failed"], line["origin_main_sha"] == git(self.clone, "rev-parse", "origin/main").strip()))
        self.assertEqual(outcomes, [(0, "ok", True, True), (0, "ok", True, True), (1, "failed", True, True)])
        self.assertEqual(self.e.last()["error_class"], "origin-stale")
        self.assertEqual(self.e.last()["fetch_failures"], 3)

    def test_a_good_fetch_resets_the_count(self):
        self.run_kb()
        git(self.clone, "remote", "set-url", "origin", str(self.e.dir / "gone.git"))
        self.run_kb()
        self.run_kb()
        git(self.clone, "remote", "set-url", "origin", str(self.origin))
        self.assertEqual(self.run_kb()[0], 0)
        self.assertFalse(self.e.last()["fetch_failed"])
        git(self.clone, "remote", "set-url", "origin", str(self.e.dir / "gone.git"))
        self.assertEqual(self.run_kb()[0], 0, "the count started again from one")


class CadenceTest(Base):
    def test_five_failing_scheduled_runs_in_six_hours_make_one_plane_page_call(self):
        results = [self.e.run("all", "--scheduled", "--sources", "knowledge", **dict(self.env, PAGE_FAIL="1")) for _ in range(5)]
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual([r[0] for r in results], [1, 0, 0, 0, 0])
        self.assertEqual([l["parts"]["knowledge"]["outcome"] for l in self.e.lines()], ["failed"] + ["skipped-cadence"] * 4)

    def test_a_manual_run_ignores_the_cadence(self):
        self.e.run("all", "--sources", "knowledge", **self.env)
        self.e.run("all", "--sources", "knowledge", **self.env)
        self.assertEqual([l["parts"]["knowledge"]["outcome"] for l in self.e.lines()], ["ok", "ok"])

    def test_a_scheduled_run_after_the_cadence_has_passed_runs_again(self):
        self.e.run("all", "--scheduled", "--sources", "knowledge", **self.env)
        self.e.run("all", "--scheduled", "--sources", "knowledge", PLANE_SYNC_KNOWLEDGE_EVERY_HOURS="0", **self.env)
        self.assertEqual([l["parts"]["knowledge"]["outcome"] for l in self.e.lines()], ["ok", "ok"])


class AllowlistTest(unittest.TestCase):
    def test_only_the_four_read_only_git_calls_are_allowed(self):
        for ok in (("fetch", "--quiet", "origin", "main"), ("ls-tree", "-r", "--name-only", "origin/main"), ("rev-parse", "origin/main"), ("show", "origin/main:docs/a.md")):
            self.assertTrue(kb.git_args_ok(ok), ok)
        for bad in (("push",), ("checkout", "main"), ("reset", "--hard"), ("fetch", "origin", "other"), ("rev-parse", "HEAD"), ("show", "HEAD:x"), ("show", "origin/main:-x"),
                    ("show", "origin/main:a", "b"), ("config", "x", "y"), ("pull",), ("merge", "origin/main")):
            self.assertFalse(kb.git_args_ok(bad), bad)
        with self.assertRaises(plane_mod.Failure) as raised:
            kb.run_git("/tmp", "push")
        self.assertEqual(raised.exception.error_class, "git-refused")

    def test_only_list_create_and_update_reach_plane_page(self):
        for bad in ("delete", "rm", "", "archive"):
            with self.assertRaises(plane_mod.Failure) as raised:
                kb.run_plane_page(bad)
            self.assertEqual(raised.exception.error_class, "plane-page-refused")

    def test_titles_carry_an_eight_hex_content_hash(self):
        self.assertRegex(kb.title_for("docs/a.md", "x"), r"^kb: docs/a\.md \[[0-9a-f]{8}\]$")
        self.assertNotEqual(kb.title_for("docs/a.md", "x"), kb.title_for("docs/a.md", "y"))


class ProjectFlagTest(Base):
    def test_the_project_flag_names_the_project_every_plane_page_call_targets(self):
        code, out, _ = self.run_kb("--project", "OTHER")
        self.assertEqual(code, 0, out)
        used = {c[c.index("--project") + 1] for c in self.calls()}
        self.assertEqual(used, {"OTHER"})
        self.assertGreater(len(self.pages()), 0)

    def test_without_the_flag_the_project_is_agent(self):
        self.assertEqual(self.run_kb()[0], 0)
        self.assertEqual({c[c.index("--project") + 1] for c in self.calls()}, {"AGENT"})


class BudgetTest(Base):
    def test_the_budget_ends_the_pass_between_plane_page_calls_and_the_next_run_resumes(self):
        class Spent:
            def __init__(self, after):
                self.after, self.looks = after, 0

            def exhausted(self):
                self.looks += 1
                return self.looks > self.after

        with mock.patch.dict(os.environ, self.env):
            counts = {"created": 0, "updated": 0, "unchanged": 0, "gone": 0, "warnings": 0}
            with self.assertRaises(plane_mod.BudgetStop):
                kb.sync(self.clone, False, Spent(2), counts)
        self.assertEqual(counts["created"], 2)
        self.assertEqual(len(self.pages()), 2)
        self.assertEqual(self.run_kb()[0], 0)
        self.assertEqual(len(self.pages()), 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
