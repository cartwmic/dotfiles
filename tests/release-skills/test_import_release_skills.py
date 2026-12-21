"""Black-box tests for dot_local/user_scripts/executable_import_release_skills.py.

Each test runs the real script as a subprocess against a throwaway chezmoi source tree, with a fake `gh` on PATH that serves
a small made-up release (a tag, its tree listing and its archive). Nothing here reaches GitHub, the real chezmoi source,
the real home directory or any deployed skill.

    python3 -m unittest discover -s tests/release-skills -v
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import inproc  # noqa: E402
import source_tree  # noqa: E402
import work_data  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local" / "user_scripts" / "executable_import_release_skills.py"
SKILLS = Path("dot_local/share/agent-harness/canonical/skills")
COMMIT = "a" * 40
MOVED_COMMIT = "b" * 40

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_GH_STATE"]))
args = sys.argv[1:]
def out(value):
    sys.stdout.write(json.dumps(value))
    sys.exit(0)
def fail(message):
    sys.stderr.write(message + "\n")
    sys.exit(1)
if args[:2] == ["release", "view"]:
    release = state["releases"].get(args[2])
    if release is None:
        fail("release not found")
    out(release)
if args[0] == "api":
    path = args[1].split("?")[0]
    if "/git/ref/tags/" in path:
        ref = state["refs"].get(path.rsplit("/", 1)[1])
        out({"object": ref}) if ref else fail("no such ref")
    if "/git/tags/" in path:
        out({"object": state["tag_objects"][path.rsplit("/", 1)[1]]})
    if "/git/trees/" in path:
        out(state["trees"][path.rsplit("/", 1)[1]])
    if "/tarball/" in path:
        sys.stdout.buffer.write(open(state["tarballs"][path.rsplit("/", 1)[1]], "rb").read())
        sys.exit(0)
fail("fake gh: unexpected " + " ".join(args))
'''


# The real script imports no bundle (IMPORTED_BUNDLES is empty), so these tests run a copy with the made-up bundles of GOOD_TREE (and the names the
# attribute test tries) switched on: the import's own machinery (diffs, orphans, symlink and path checks) stays tested. PinsOnlyTests runs the real one.
IMPORTED = ("using-foo-provider", "using-other", "using-root-thing", "dot_extra", "private_x", "x.tmpl", ".hidden")


def importer_text():
    text = SCRIPT.read_text()
    assert text.count("IMPORTED_BUNDLES = ()") == 1, "the script no longer declares an empty IMPORTED_BUNDLES"
    return text.replace("IMPORTED_BUNDLES = ()", "IMPORTED_BUNDLES = %r" % (IMPORTED,))


def blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


# The four Loop Engine skills dotfiles retired on 2026-12-05: the tag still ships them, and the importer skips them (SKIPPED_BUNDLES).
RETIRED_BUNDLES = {
    "skills/using-loop-engine/SKILL.md": b"root skill v1\n",
    "skills/coordinating-loop-engine/SKILL.md": b"coordinating skill\n",
    "crates/lean-change-provider/skills/using-lean-change-provider/SKILL.md": b"lean-change skill\n",
    "crates/policy-document-provider/skills/using-policy-document-provider/SKILL.md": b"policy-document skill\n",
}
# The research crate: shipped by the tag, imported by nobody (SKIPPED_BUNDLES).
RESEARCH_BUNDLES = {
    "crates/research/README.md": b"research readme\n",
    "crates/research/data/r.json": b"{}\n",
    "crates/research/skills/using-research-provider/SKILL.md": b"research skill\n",
    "crates/research/skills/using-generate-prd/SKILL.md": b"generate prd skill\n",
}
# Docs the tag ships that nothing imports.
UNIMPORTED_DOCS = {
    "docs/agent-usage.md": b"agent usage v1\n",
    "docs/PRD.md": b"prd\n",
    "docs/not-a-reference.md": b"stays in the repo\n",
}
GOOD_TREE = {
    **RETIRED_BUNDLES,
    **UNIMPORTED_DOCS,
    "skills/using-root-thing/SKILL.md": b"root thing v1\n",  # a repo-root skill that is not skipped: the non-crate branch of plan_bundles
    "crates/foo-provider/README.md": b"foo readme\n",
    "crates/foo-provider/data/a.json": b"{\"a\":1}\n",
    "crates/foo-provider/data/deep/b.txt": b"b\n",
    "crates/foo-provider/docs/d.md": b"d\n",
    "crates/foo-provider/src/lib.rs": b"not a reference\n",
    "crates/foo-provider/skills/using-foo-provider/SKILL.md": b"foo skill v1\n",
    "crates/foo-provider/skills/using-other/SKILL.md": b"other skill\n",
    **RESEARCH_BUNDLES,
}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.dir = self.make_dir()
        self.source = self.dir / "source"
        (self.source / SKILLS).mkdir(parents=True)
        (self.source / "dot_config/mise").mkdir(parents=True)
        self.home = self.dir / "home"
        self.home.mkdir()
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.script = self.dir / "import_release_skills_with_test_bundles.py"
        self.script.write_text(importer_text())
        self.state_path = self.dir / "state.json"
        self.state = {"releases": {}, "refs": {}, "tag_objects": {}, "trees": {}, "tarballs": {}}
        self.release("v1.0.0", dict(GOOD_TREE))

    def make_dir(self):
        """The test's own empty folder, removed after it."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def release(self, tag, files, commit=COMMIT, modes=None, **release):
        """Serve a release: a tree listing with real blob hashes and an archive of the same files."""
        modes = modes or {}
        tree = [{"path": p, "type": "blob", "mode": modes.get(p, "100644"), "sha": blob_sha(d)} for p, d in files.items()]
        archive = self.dir / ("archive-%s.tgz" % commit)
        with tarfile.open(archive, "w:gz") as tar:
            for path, data in files.items():
                info = tarfile.TarInfo("owner-repo-%s/%s" % (commit[:7], path))
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.state["releases"][tag] = {"tagName": tag, "isDraft": False, "isPrerelease": False, **release}
        self.state["refs"][tag] = {"type": "commit", "sha": commit}
        self.state["trees"][commit] = {"truncated": False, "tree": tree}
        self.state["tarballs"][commit] = str(archive)
        self.state_path.write_text(json.dumps(self.state))

    def run_tool(self, *argv, **env):
        merged = {**os.environ, "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "FAKE_GH_STATE": str(self.state_path),
                  "HOME": str(self.home), "XDG_STATE_HOME": str(self.dir / "state"), "AGENT_HARNESS_CANONICAL_ROOT": str(self.dir / "deployed"), **env}
        return inproc.run(self.script, *argv, env=merged)  # a real start the first time, in process after (tests/support/inproc.py)

    def do_import(self, *flags, tag="v1.0.0"):
        return self.run_tool("import", tag, "--source", str(self.source), *flags)

    def tree_state(self):
        base = self.source / SKILLS
        return {p.relative_to(base).as_posix(): p.read_bytes() for p in sorted(base.rglob("*")) if p.is_file()}


class ImportTests(Fixture):
    @pruned
    def test_dry_run_reports_and_writes_nothing(self):
        result = self.do_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("commit " + COMMIT, result.stdout)
        self.assertIn("using-foo-provider", result.stdout)
        self.assertIn("dry run", result.stdout)
        self.assertEqual(self.tree_state(), {})

    @pruned
    def test_apply_writes_exactly_the_manifest_bytes(self):
        result = self.do_import("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = {
            "using-root-thing/SKILL.md": b"root thing v1\n",
            "using-foo-provider/SKILL.md": b"foo skill v1\n",
            "using-foo-provider/references/README.md": b"foo readme\n",
            "using-foo-provider/references/data/a.json": b'{"a":1}\n',
            "using-foo-provider/references/data/deep/b.txt": b"b\n",
            "using-foo-provider/references/docs/d.md": b"d\n",
            "using-other/SKILL.md": b"other skill\n",  # a crate's references go to using-<crate> only
        }
        self.assertEqual(self.tree_state(), expected)  # none of the six skipped bundles, no references/agent-usage.md, no references/PRD.md
        again = self.do_import()
        self.assertIn("+0 added  ~0 changed  -0 orphan", again.stdout)
        self.assertEqual([l for l in again.stdout.splitlines() if l.startswith("    ")], [])  # no per-file change lines

    @pruned
    def test_update_changes_only_what_differs(self):
        self.do_import("--apply")
        files = dict(GOOD_TREE)
        files["crates/foo-provider/skills/using-foo-provider/SKILL.md"] = b"foo skill v2\n"
        files["crates/foo-provider/data/new.json"] = b"[]\n"
        self.release("v1.1.0", files, commit="c" * 40)
        dry = self.do_import(tag="v1.1.0")
        self.assertIn("change  using-foo-provider/SKILL.md", dry.stdout)
        self.assertIn("add     using-foo-provider/references/data/new.json", dry.stdout)
        self.assertEqual(self.tree_state()["using-foo-provider/SKILL.md"], b"foo skill v1\n")
        self.assertEqual(self.do_import("--apply", tag="v1.1.0").returncode, 0)
        state = self.tree_state()
        self.assertEqual(state["using-foo-provider/SKILL.md"], b"foo skill v2\n")
        self.assertEqual(state["using-foo-provider/references/data/new.json"], b"[]\n")

    def test_orphan_blocks_apply_until_pruned(self):
        self.do_import("--apply")
        orphan = self.source / SKILLS / "using-foo-provider/references/data/old.json"
        orphan.write_text("stale")
        (self.source / SKILLS / "using-foo-provider/SKILL.md").write_text("edited locally\n")
        before = self.tree_state()
        blocked = self.do_import("--apply")
        self.assertEqual(blocked.returncode, 3)
        self.assertIn("ORPHAN using-foo-provider/references/data/old.json", " ".join(blocked.stdout.split()))
        self.assertEqual(self.tree_state(), before)  # nothing written, not even the file that differs
        self.assertEqual(self.do_import("--apply", "--prune").returncode, 0)
        self.assertFalse(orphan.exists())
        self.assertEqual(self.tree_state()["using-foo-provider/SKILL.md"], b"foo skill v1\n")

    def test_other_bundles_are_never_touched(self):
        mine = self.source / SKILLS / "my-own-skill/SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("mine\n")
        self.do_import("--apply", "--prune")
        self.assertEqual(mine.read_text(), "mine\n")

    def test_annotated_tag_is_followed_to_its_commit(self):
        self.state["refs"]["v1.0.0"] = {"type": "tag", "sha": "d" * 40}
        self.state["tag_objects"]["d" * 40] = {"type": "commit", "sha": COMMIT}
        self.state_path.write_text(json.dumps(self.state))
        self.assertIn("commit " + COMMIT, self.do_import().stdout)

    def test_a_moved_tag_is_refused(self):
        self.assertEqual(self.do_import("--expect-commit", COMMIT[:12]).returncode, 0)
        self.state["refs"]["v1.0.0"] = {"type": "commit", "sha": MOVED_COMMIT}
        self.release("v1.0.0", dict(GOOD_TREE), commit=MOVED_COMMIT)
        result = self.do_import("--apply", "--expect-commit", COMMIT[:12])
        self.assertEqual(result.returncode, 1)
        self.assertIn("moved", result.stderr)
        self.assertEqual(self.tree_state(), {})

    def test_unpublished_or_unknown_tags_are_refused(self):
        self.release("v2.0.0-rc.1", dict(GOOD_TREE), commit="e" * 40, isPrerelease=True)
        self.release("v3.0.0", dict(GOOD_TREE), commit="f" * 40, isDraft=True)
        for tag in ("v2.0.0-rc.1", "v3.0.0", "v9.9.9"):
            with self.subTest(tag=tag):
                result = self.do_import("--apply", tag=tag)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.tree_state(), {})

    def test_an_archive_that_differs_from_the_tree_is_refused(self):
        files = dict(GOOD_TREE)
        self.release("v1.0.0", files)
        tampered = dict(files, **{"crates/foo-provider/data/a.json": b'{"a":2}\n'})
        archive = self.dir / "tampered.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            for path, data in tampered.items():
                info = tarfile.TarInfo("owner-repo-%s/%s" % (COMMIT[:7], path))
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.state["tarballs"][COMMIT] = str(archive)
        self.state_path.write_text(json.dumps(self.state))
        result = self.do_import("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("blob hash", result.stderr)
        self.assertEqual(self.tree_state(), {})

    def test_an_archive_of_another_commit_is_refused(self):
        archive = self.dir / "other.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            for path, data in GOOD_TREE.items():
                info = tarfile.TarInfo("owner-repo-%s/%s" % (MOVED_COMMIT[:7], path))
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.state["tarballs"][COMMIT] = str(archive)
        self.state_path.write_text(json.dumps(self.state))
        result = self.do_import("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not commit", result.stderr)
        self.assertEqual(self.tree_state(), {})

    def test_unsafe_files_in_a_bundle_are_refused(self):
        cases = {
            "symlink": ({"crates/foo-provider/data/link": b"a.json"}, {"crates/foo-provider/data/link": "120000"}, "mode"),
            "chezmoi attribute": ({"crates/foo-provider/data/dot_hidden": b"x\n"}, {}, "chezmoi"),
            "template": ({"crates/foo-provider/data/x.tmpl": b"x\n"}, {}, "chezmoi"),
            "empty": ({"crates/foo-provider/data/empty.txt": b""}, {}, "empty"),
        }
        for label, (extra, modes, message) in cases.items():
            with self.subTest(label):
                self.release("v1.0.0", {**GOOD_TREE, **extra}, modes=modes)
                result = self.do_import("--apply")
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.tree_state(), {})

    def test_a_bundle_name_chezmoi_would_read_as_an_attribute_is_refused(self):
        for name in ("dot_extra", "private_x", "x.tmpl", ".hidden"):
            with self.subTest(name=name):
                self.release("v1.0.0", {**GOOD_TREE, "skills/%s/SKILL.md" % name: b"x\n"})
                result = self.do_import("--apply")
                self.assertEqual(result.returncode, 1)
                self.assertIn("bundle name", result.stderr)
                self.assertEqual(self.tree_state(), {})

    def test_a_symlinked_directory_in_a_bundle_is_refused_and_nothing_is_written_through_it(self):
        self.do_import("--apply")
        outside = self.dir / "outside"
        outside.mkdir()
        data = self.source / SKILLS / "using-foo-provider/references/data"
        data.rename(outside / "data")
        data.symlink_to(outside / "data")
        before = {p.relative_to(outside).as_posix(): p.read_bytes() for p in outside.rglob("*") if p.is_file()}
        files = dict(GOOD_TREE, **{"crates/foo-provider/data/a.json": b'{"a":99}\n', "crates/foo-provider/data/new.json": b"[]\n"})
        self.release("v1.1.0", files, commit="c" * 40)
        for flags in ((), ("--apply",)):
            result = self.do_import(*flags, tag="v1.1.0")
            self.assertEqual(result.returncode, 1)
            self.assertIn("symlink", result.stderr)
        self.assertEqual({p.relative_to(outside).as_posix(): p.read_bytes() for p in outside.rglob("*") if p.is_file()}, before)

    @pruned
    def test_a_symlinked_bundle_root_is_refused(self):
        self.do_import("--apply")
        outside = self.dir / "outside-root"
        (self.source / SKILLS / "using-other").rename(outside)
        (self.source / SKILLS / "using-other").symlink_to(outside)
        self.release("v1.1.0", dict(GOOD_TREE, **{"crates/foo-provider/skills/using-other/SKILL.md": b"new\n"}), commit="c" * 40)
        result = self.do_import("--apply", tag="v1.1.0")
        self.assertEqual(result.returncode, 1)
        self.assertEqual((outside / "SKILL.md").read_bytes(), b"other skill\n")

    def test_a_dangling_symlink_as_a_bundle_root_is_refused_before_any_write(self):
        (self.source / SKILLS / "using-other").symlink_to(self.dir / "nowhere")
        for flags in ((), ("--apply",)):
            result = self.do_import(*flags)
            self.assertEqual(result.returncode, 1)
            self.assertIn("symlink", result.stderr)
        self.assertEqual({p.name for p in (self.source / SKILLS).iterdir()}, {"using-other"})  # earlier bundles were not written
        self.assertFalse((self.dir / "nowhere").exists())

    def test_an_executable_bit_in_the_tag_is_dropped_not_refused(self):
        self.release("v1.0.0", dict(GOOD_TREE), modes={"crates/foo-provider/data/a.json": "100755"})
        self.assertEqual(self.do_import("--apply").returncode, 0)

    def test_a_tag_that_ships_no_skill_at_all_is_a_success_that_writes_nothing(self):
        self.release("v1.0.0", {"README.md": b"x\n"})
        result = self.do_import("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 bundles, 0 files", result.stdout)
        self.assertEqual(self.tree_state(), {})

    def test_the_six_skipped_bundles_are_never_named_or_written(self):
        skipped = ("using-loop-engine", "coordinating-loop-engine", "using-lean-change-provider", "using-policy-document-provider",
                   "using-research-provider", "using-generate-prd")
        for flags in ((), ("--apply",)):
            output = self.do_import(*flags).stdout
            for name in skipped:
                self.assertNotIn(name, output)
        self.assertEqual({n for n in skipped if (self.source / SKILLS / n).exists()}, set())

    @pruned
    def test_pins_move_with_the_import_and_only_the_four_tool_lines(self):
        config = self.source / "dot_config/mise/config.toml"
        original = (
            'gh = "latest"\n'
            'loop-engine = { version = "0.9.0", matching_regex = "^loop-cli-", rename_exe = "loop-engine" }\n'
            'lean-change = { version = "0.9.0", matching_regex = "^lean-change-provider-", rename_exe = "lean-change" }\n'
            'policy-document = { version = "0.9.0", matching_regex = "^policy-document-provider-", rename_exe = "policy-document" }\n'
            'bookends-check = { version = "0.9.0", matching_regex = "^bookends-check-", rename_exe = "bookends-check" }\n'
            'other = { version = "0.9.0" }\n'
            'research = { version = "0.9.0", matching_regex = "^research-provider-", rename_exe = "research" }\n'  # no longer a Loop Engine pin here: left alone
        )
        config.write_text(original)
        self.assertEqual(self.do_import("--apply").returncode, 0)
        self.assertEqual(config.read_text(), original)  # no --pins, no pin change
        self.assertEqual(self.do_import("--pins", "--apply", "--prune").returncode, 0)
        moved = original.replace('version = "0.9.0", matching', 'version = "1.0.0", matching')
        self.assertEqual(config.read_text(), moved.replace('research = { version = "1.0.0"', 'research = { version = "0.9.0"'))
        self.assertIn('other = { version = "0.9.0" }', config.read_text())

    @pruned
    def test_pins_move_the_bookends_check_pin(self):
        config = self.source / "dot_config/mise/config.toml"
        line = 'bookends-check = { version = "%s", matching_regex = "^bookends-check-", rename_exe = "bookends-check" }\n'
        others = "".join(
            '%s = { version = "0.9.0", matching_regex = "^%s-", rename_exe = "%s" }\n' % (n, n, n)
            for n in ("loop-engine", "lean-change", "policy-document")
        )
        config.write_text(others + line % "0.9.0")
        self.assertEqual(self.do_import("--pins", "--apply", "--prune").returncode, 0)
        self.assertIn(line % "1.0.0", config.read_text())

    def test_pins_refuse_a_config_without_the_bookends_check_pin(self):
        config = self.source / "dot_config/mise/config.toml"
        config.write_text("".join(
            '%s = { version = "0.9.0", matching_regex = "^%s-", rename_exe = "%s" }\n' % (n, n, n)
            for n in ("loop-engine", "lean-change", "policy-document")
        ))
        result = self.do_import("--pins", "--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("found 3", result.stderr)

    @pruned
    def test_the_pins_flag_says_how_many_tools_it_moves(self):
        result = self.run_tool("import", "--help")
        self.assertIn("also move the four mise tool pins", " ".join(result.stdout.split()))

    @pruned
    def test_pins_refuse_a_config_that_does_not_have_the_four_lines(self):
        (self.source / "dot_config/mise/config.toml").write_text('gh = "latest"\n')
        result = self.do_import("--pins", "--apply")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.tree_state(), {})


class CheckTests(Fixture):
    """`check`: the import as a dry run on an untagged commit of a local git checkout. The bundles in the source are the ones a first import wrote."""

    PINS = "".join('%s = { version = "0.9.0", matching_regex = "^%s-", rename_exe = "%s" }\n' % (tool, archive, tool)
                   for tool, archive in (("loop-engine", "loop-cli"), ("lean-change", "lean-change-provider"), ("policy-document", "policy-document-provider"),
                                         ("bookends-check", "bookends-check")))
    PLAN = {"releases": [{"artifacts": ["%s-aarch64-apple-darwin.tar.xz" % a for a in ("loop-cli", "lean-change-provider", "policy-document-provider", "research-provider", "bookends-check")]  # the release still ships research; no pin names it
                          + ["source.tar.gz", "loop-cli-installer.sh"]}]}

    def setUp(self):
        super().setUp()
        self.assertEqual(self.do_import("--apply").returncode, 0)
        (self.source / "dot_config/mise/config.toml").write_text(self.PINS)
        self.repo = self.dir / "release-repo"
        self.write_repo(GOOD_TREE)
        self.plan = self.dir / "plan.json"
        self.plan.write_text(json.dumps(self.PLAN))

    def git(self, *argv):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *argv], check=True, capture_output=True)

    def write_repo(self, files):
        """Commit exactly these files to the release checkout."""
        self.repo.mkdir(exist_ok=True)
        if not (self.repo / ".git").exists():
            self.git("init", "-q")
        for path in self.repo.rglob("*"):
            if path.is_file() and ".git" not in path.relative_to(self.repo).parts:
                path.unlink()
        for path, data in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_bytes(data)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "release")

    def check(self, *flags, **env):
        return self.run_tool("check", "--repo-dir", str(self.repo), "--source", str(self.source), *flags, **env)

    @pruned
    def test_a_release_the_bump_can_take_passes_and_nothing_is_written(self):
        before = self.tree_state()
        result = self.check("--plan", str(self.plan))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("4 pins resolve", result.stdout)
        self.assertEqual(self.tree_state(), before)

    @pruned
    def test_it_needs_neither_a_published_release_nor_gh(self):
        self.state_path.write_text(json.dumps({"releases": {}, "refs": {}, "tag_objects": {}, "trees": {}, "tarballs": {}}))
        self.assertEqual(self.check().returncode, 0)

    def test_a_commit_without_a_doc_nothing_imports_still_passes(self):
        files = {p: d for p, d in GOOD_TREE.items() if p not in UNIMPORTED_DOCS}
        self.write_repo(files)
        result = self.check("--plan", str(self.plan))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("4 pins resolve", result.stdout)

    def test_a_file_the_bundle_holds_that_the_commit_no_longer_ships_stops_naming_the_file(self):
        files = dict(GOOD_TREE)
        del files["crates/foo-provider/docs/d.md"]
        self.write_repo(files)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("using-foo-provider/references/docs/d.md", result.stderr)
        self.assertIn(".chezmoiremove", result.stderr)

    def test_an_empty_file_stops_it(self):
        files = dict(GOOD_TREE)
        files["skills/using-root-thing/SKILL.md"] = b""
        self.write_repo(files)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("skills/using-root-thing/SKILL.md is empty", result.stderr)

    @pruned
    def test_an_unsafe_file_stops_it(self):
        self.write_repo(GOOD_TREE)
        (self.repo / "skills/using-root-thing/link").symlink_to("SKILL.md")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "link")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("120000", result.stderr)

    def test_a_pin_that_matches_no_planned_archive_stops_naming_the_pin(self):
        plan = {"releases": [{"artifacts": [a.replace("loop-cli", "loop-engine-cli") for a in self.PLAN["releases"][0]["artifacts"]]}]}
        self.plan.write_text(json.dumps(plan))
        result = self.check("--plan", str(self.plan))
        self.assertEqual(result.returncode, 1)
        self.assertIn("pin loop-engine", result.stderr)
        self.assertIn("^loop-cli-", result.stderr)

    def test_a_config_without_the_four_pins_stops_it(self):
        (self.source / "dot_config/mise/config.toml").write_text(self.PINS.splitlines(True)[0])
        result = self.check("--plan", str(self.plan))
        self.assertEqual(result.returncode, 1)
        self.assertIn("found 1", result.stderr)

    def log_lines(self):
        path = self.dir / "state" / "import-release-skills" / "log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_each_run_leaves_one_json_line_that_replays_it(self):
        self.assertEqual(self.check("--plan", str(self.plan), XDG_STATE_HOME=str(self.dir / "state")).returncode, 0)
        files = dict(GOOD_TREE)
        del files["crates/foo-provider/docs/d.md"]
        self.write_repo(files)
        self.assertEqual(self.check("--plan", str(self.plan), XDG_STATE_HOME=str(self.dir / "state")).returncode, 1)
        passed, refused = self.log_lines()
        self.assertEqual((passed["action"], passed["outcome"], passed["plan"]), ("check", "pass", True))
        self.assertEqual((refused["outcome"], len(refused["commit"])), ("refused", 40))
        self.assertIn("using-foo-provider/references/docs/d.md", refused["reason"])
        self.assertNotEqual(passed["commit"], refused["commit"])

    def test_a_log_that_cannot_be_written_does_not_change_the_result(self):
        blocked = self.dir / "blocked"
        blocked.write_text("a file, not a directory\n")
        self.assertEqual(self.check(XDG_STATE_HOME=str(blocked)).returncode, 0)

    @pruned
    def test_a_subfolder_of_the_checkout_reads_the_whole_tree(self):
        result = self.run_tool("check", "--repo-dir", str(self.repo / "docs"), "--source", str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_plan_that_cannot_be_read_stops_it_with_a_message(self):
        for text in (None, "not json"):
            if text is not None:
                self.plan.write_text(text)
            else:
                self.plan.unlink()
            result = self.check("--plan", str(self.plan))
            self.assertEqual(result.returncode, 1)
            self.assertIn("cannot read the mise config or the release plan", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_a_revision_that_does_not_exist_stops_it(self):
        result = self.check("--rev", "no-such-rev")
        self.assertEqual(result.returncode, 1)
        self.assertIn("git ls-tree", result.stderr)


class PinsOnlyTests(Fixture):
    """A tag whose every skill bundle is skipped (the real case since 2026-12-05): the import moves the four pins and nothing else, and `check` passes."""

    PINS = "".join('%s = { version = "0.9.0", matching_regex = "^%s-", rename_exe = "%s" }\n' % (tool, archive, tool)
                   for tool, archive in (("loop-engine", "loop-cli"), ("lean-change", "lean-change-provider"),
                                         ("policy-document", "policy-document-provider"), ("bookends-check", "bookends-check")))
    SKIPPED_ONLY = {**RETIRED_BUNDLES, **RESEARCH_BUNDLES, **UNIMPORTED_DOCS, "crates/foo-provider/src/lib.rs": b"not a skill\n"}

    def setUp(self):
        super().setUp()
        self.script = SCRIPT  # the real one: it imports nothing
        self.release("v1.0.0", dict(self.SKIPPED_ONLY))
        self.config = self.source / "dot_config/mise/config.toml"
        self.config.write_text('gh = "latest"\n' + self.PINS)
        mine = self.source / SKILLS / "my-own-skill/SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("mine\n")

    def test_the_import_succeeds_with_no_bundle_and_moves_only_the_four_pin_lines(self):
        before = self.tree_state()
        result = self.do_import("--pins", "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 bundles, 0 files", result.stdout)
        self.assertEqual(self.tree_state(), before)  # the canonical tree is unchanged and holds none of the retired names
        self.assertEqual(list(before), ["my-own-skill/SKILL.md"])
        self.assertEqual(self.config.read_text(), 'gh = "latest"\n' + self.PINS.replace('version = "0.9.0"', 'version = "1.0.0"'))

    def test_work_guide_runs_the_checkout_importer_on_linux_and_macos(self):
        work = source_tree.ScratchChezmoi("axon-work-computer")
        tool = SCRIPT.relative_to(ROOT)
        (self.source / tool).parent.mkdir(parents=True)
        shutil.copy(ROOT / tool, self.source / tool)
        env = source_tree.chezmoi_env(self.home, REPO=str(self.source), FAKE_GH_STATE=str(self.state_path))
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        for system in ("linux", "darwin"):
            with self.subTest(system=system):
                data = json.dumps({**work_data.WORK_DATA, "chezmoi": {"os": system}})
                guide = work.run("cat", "--override-data", data, work.home / ".local/share/agent-harness/README.md", text=True, check=True)
                deployed = work.run("cat", "--override-data", data, work.home / ".local/user_scripts/import_release_skills.py", check=True)
                self.assertEqual(deployed.stdout, (ROOT / tool).read_bytes())
                lines = guide.stdout.splitlines()
                index = lines.index(f'TOOL="$REPO/{tool}"')
                preview = lines[index + 1].split("#")[0].strip()
                self.assertEqual(preview, 'python3 "$TOOL" import vX.Y.Z --source "$REPO" --pins')
                command = lines[index] + "\n" + preview.replace("vX.Y.Z", "v1.0.0")
                result = subprocess.run(["sh", "-ec", command], cwd=self.source, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("pins: 0.9.0 -> 1.0.0", result.stdout)
                self.assertIn("dry run: nothing written", result.stdout)

    def test_manual_pin_preview_and_apply_follow_the_managed_file(self):
        guide = source_tree.ScratchChezmoi()
        mise = self.source / "dot_config/mise"
        (mise / "conf.d").mkdir()
        shutil.copy(ROOT / "dot_config/mise/.chezmoiignore", mise)
        shutil.copy(ROOT / "dot_config/mise/conf.d/00-personal.toml.tmpl", mise / "conf.d")
        (mise / "conf.d/container.toml.tmpl").write_text('{{ include "dot_config/mise/config.toml" }}')
        (self.source / ".chezmoiignore").write_text(
            '{{ if (includeTemplate "container" . | fromJson).enabled }}\n.config/mise/config.toml\n'
            '{{ else }}\n.config/mise/conf.d/container.toml\n{{ end }}\n')
        shutil.copytree(ROOT / ".chezmoitemplates", self.source / ".chezmoitemplates")
        for profile, pod, target in (("personal", False, "conf.d/00-personal.toml"),
                                     ("personal", True, "conf.d/container.toml"),
                                     ("axon-work-computer", False, "config.toml")):
            if pod and sys.platform != "linux":
                continue
            with self.subTest(profile=profile, pod=pod):
                home = self.dir / (profile + str(pod))
                (home / ".config/mise/conf.d").mkdir(parents=True)
                (home / ".local/share/agent-harness/canonical/skills").mkdir(parents=True)
                config = home / ".config/chezmoi/chezmoi.json"
                config.parent.mkdir(parents=True)
                config.write_text(json.dumps({"data": {"profile": profile, "container": {"enabled": pod}}}))
                env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}
                result = self.run_tool("import", "v1.0.0", "--source", str(self.source), "--pins", "--apply", **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                if profile == "personal":
                    data = json.dumps({"container": {"enabled": pod}})
                    readme = guide.run("cat", "--override-data", data, guide.home / ".local/share/agent-harness/README.md", text=True, check=True)
                    self.assertIn("generic preview path", readme.stdout)
                    prefix = 'chezmoi --source "$REPO" apply --dry-run --verbose ~/.local/share/agent-harness/canonical/skills '
                    preview, = [line.strip() for line in readme.stdout.splitlines() if line.strip().startswith(prefix)]
                    self.assertEqual(preview, prefix + "~/.config/mise/" + target)
                    env["REPO"] = str(self.source)
                else:
                    preview = next(line for line in result.stdout.splitlines() if "apply --dry-run" in line)
                    preview = preview.split("; ")[1].removesuffix(",")
                dest = home / ".config/mise" / target
                for command in (preview, preview.replace(" --dry-run --verbose", "")):
                    done = subprocess.run(["sh", "-ec", command], env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    if command == preview:
                        self.assertIn(".config/mise/" + target, done.stdout)
                        self.assertFalse(dest.exists())
                self.assertIn("1.0.0", dest.read_text())
                self.assertEqual(list((home / ".config/mise").rglob("*.toml")), [dest])

    def release_repo(self, files):
        repo = self.dir / "release-repo"
        repo.mkdir(exist_ok=True)
        for path, data in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_bytes(data)
        for argv in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "release")):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *argv], check=True, capture_output=True)
        return repo

    def test_a_new_bundle_in_the_tag_stops_the_import_and_the_check_naming_it_and_writes_nothing(self):
        """A skill the owner has not decided on would reach both profiles (the work Mac too): the import stops, whatever the bump would do with it."""
        files = {**self.SKIPPED_ONLY, "skills/using-bookends-check/SKILL.md": b"new skill\n"}
        self.release("v1.0.0", files)
        before, config = self.tree_state(), self.config.read_text()
        result = self.do_import("--pins", "--apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("using-bookends-check", result.stderr)
        self.assertIn("SKIPPED_BUNDLES", result.stderr)
        self.assertEqual((self.tree_state(), self.config.read_text()), (before, config))
        plan = self.dir / "plan.json"
        plan.write_text(json.dumps(CheckTests.PLAN))
        checked = self.run_tool("check", "--repo-dir", str(self.release_repo(files)), "--source", str(self.source), "--plan", str(plan))
        self.assertEqual(checked.returncode, 1)
        self.assertIn("using-bookends-check", checked.stderr)

    def test_check_passes_on_that_tree_and_resolves_the_four_pins(self):
        repo = self.release_repo(self.SKIPPED_ONLY)
        plan = self.dir / "plan.json"
        plan.write_text(json.dumps(CheckTests.PLAN))
        before = self.tree_state()
        result = self.run_tool("check", "--repo-dir", str(repo), "--source", str(self.source), "--plan", str(plan))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 bundles, 0 files", result.stdout)
        self.assertIn("4 pins resolve", result.stdout)
        self.assertEqual(self.tree_state(), before)


class VerifyDeployedTests(Fixture):
    def setUp(self):
        super().setUp()
        self.do_import("--apply")
        self.deployed = self.dir / "deployed" / "skills"
        for name in ("using-root-thing", "using-foo-provider", "using-other"):
            for path in (self.source / SKILLS / name).rglob("*"):
                if path.is_file():
                    target = self.deployed / path.relative_to(self.source / SKILLS)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(path.read_bytes())
            for harness in (".claude/skills", ".codex/skills", ".pi/agent/skills"):
                link = self.home / harness / name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(self.deployed / name)

    def verify(self, *names):
        return self.run_tool("verify-deployed", *names, "--source", str(self.source))

    def test_matching_deployment_and_links_pass(self):
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("3 bundle(s) checked, 0 problem(s)", result.stdout)

    @pruned
    def test_changed_missing_and_orphan_deployed_files_fail(self):
        (self.deployed / "using-foo-provider/SKILL.md").write_text("drift\n")
        (self.deployed / "using-foo-provider/references/README.md").unlink()
        (self.deployed / "using-foo-provider/references/data/old.json").write_text("stale")
        result = self.verify()
        self.assertEqual(result.returncode, 1)
        self.assertIn("differs in the deployment: SKILL.md", result.stdout)
        self.assertIn("missing from the deployment: references/README.md", result.stdout)
        self.assertIn("ORPHAN in the deployment (apply does not delete it): references/data/old.json", result.stdout)

    def test_a_missing_or_wrong_harness_link_fails(self):
        (self.home / ".claude/skills/using-other").unlink()
        wrong = self.home / ".codex/skills/using-other"
        wrong.unlink()
        wrong.symlink_to(self.deployed / "using-foo-provider")
        result = self.verify("using-other")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no link at", result.stdout)
        self.assertIn("does not link to", result.stdout)

    def test_a_bundle_that_is_not_deployed_fails(self):
        import shutil
        shutil.rmtree(self.deployed / "using-other")
        result = self.verify("using-other")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not deployed", result.stdout)

    def test_an_unknown_name_fails(self):
        self.assertEqual(self.verify("nope").returncode, 1)

    def test_a_chezmoi_executable_prefix_is_not_part_of_the_deployed_name(self):
        source_file = self.source / SKILLS / "using-other/executable_run.sh"
        source_file.write_text("#!/bin/sh\n")
        (self.deployed / "using-other/run.sh").write_text("#!/bin/sh\n")
        self.assertEqual(self.verify("using-other").returncode, 0)


if __name__ == "__main__":
    unittest.main()
