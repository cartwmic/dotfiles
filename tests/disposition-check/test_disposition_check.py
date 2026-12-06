"""Black-box test for dot_local/share/agent-harness/bin/executable_disposition-check.

The fixture is the past mistake, written generically: a review finding whose fix is an artifact outside
the diff (a ticket, a doc, a config change elsewhere) was marked fixed with only a commit sha, so the log
looked fixed while nothing in it could be checked. The check must refuse that disposition and accept the
corrected one. The git repo is a scratch one; nothing here writes inside the dotfiles checkout.

    python3 -m unittest discover -s tests/disposition-check -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import gitcopy  # noqa: E402
import inproc  # noqa: E402  the first run of the script is a real start, later runs in this process as `python script` (tests/support/inproc.py)
import old_suite  # noqa: E402
from old_suite import pruned  # noqa: E402
SCRIPT = ROOT / "dot_local/share/agent-harness/bin/executable_disposition-check"

OUTSIDE = "0123456789abcdef0123456789abcdef01234567"

# The content rule (a squash) needs `git merge-tree --write-tree`, which git 2.40 added. The kgate image has 2.43.7 (kgate.toml); an older git skips these tests.
_git_version = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.split()[-1].split(".")
MERGE_TREE_WRITE_TREE = tuple(int(x) for x in _git_version[:2]) >= (2, 40)


def disposition(fid, **kw):
    rec = {"event": "disposition", "at": "2026-11-19T00:00:00Z", "id": fid, "outcome": "fixed"}
    rec.update(kw)
    return json.dumps(rec)


class Scratch(unittest.TestCase):
    """A scratch folder, a git repo in it, and the check run against it."""

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args):
        done = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def log(self, *lines, name="findings.jsonl"):
        p = Path(self.tmp) / name
        p.write_text("\n".join(lines) + "\n")
        return str(p)

    def run_check(self, *args):
        # the run log goes to a scratch file, never to the real state folder
        env = dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog)
        return inproc.run(SCRIPT, *args, env=env, timeout=30, isolated=False)

    def run_records(self):
        p = Path(self.runlog)
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


class DispositionCheck(Scratch):
    _seed_tmp = None
    _seed_repo = None
    _seed_shas = None

    @classmethod
    def setUpClass(cls):
        if old_suite.OLD:
            return
        cls._seed_tmp = tempfile.mkdtemp(prefix="disp-check-seed-")
        cls.addClassCleanup(shutil.rmtree, cls._seed_tmp, True)
        repo = Path(cls._seed_tmp) / "repo"
        repo.mkdir()
        def g(*args):
            return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30, check=True)
        g("init", "-q", ".")
        g("config", "user.email", "test@example.invalid")
        g("config", "user.name", "test")
        (repo / "f").write_text("root\n")
        g("add", "f")
        g("commit", "-qm", "root")
        root_sha = g("rev-parse", "HEAD").stdout.strip()
        (repo / "f").write_text("base\n")
        g("commit", "-qam", "base")
        base_sha = g("rev-parse", "HEAD").stdout.strip()
        (repo / "f").write_text("head\n")
        g("commit", "-qam", "fix")
        head_sha = g("rev-parse", "HEAD").stdout.strip()
        cls._seed_repo = repo
        cls._seed_shas = (root_sha, base_sha, head_sha)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.runlog = str(Path(self.tmp) / "run-log" / "log.jsonl")
        self.repo = Path(self.tmp) / "repo"
        if self._seed_repo is not None:
            gitcopy.copytree(self._seed_repo, self.repo)
            self.root, self.base, self.head = self._seed_shas
            return
        self.repo.mkdir()
        self.git("init", "-q", ".")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "test")
        (self.repo / "f").write_text("root\n")
        self.git("add", "f")
        self.git("commit", "-qm", "root")
        self.root = self.git("rev-parse", "HEAD").stdout.strip()
        (self.repo / "f").write_text("base\n")
        self.git("commit", "-qam", "base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        (self.repo / "f").write_text("head\n")
        self.git("commit", "-qam", "fix")
        self.head = self.git("rev-parse", "HEAD").stdout.strip()


    def test_the_past_mistake_fails_a_sha_outside_the_change(self):
        log = self.log(disposition("r1.f1", sha=OUTSIDE))
        out = self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("r1.f1", out.stderr)
        self.assertIn("artifact", out.stderr)

    def test_the_corrected_disposition_names_the_artifact(self):
        log = self.log(disposition("r1.f1", sha=OUTSIDE, artifact="docs/follow-up.md"))
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)

    def test_an_artifact_alone_passes(self):
        log = self.log(disposition("r1.f1", artifact="PROJ-123"))
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)

    def test_a_sha_of_the_change_passes_without_an_artifact(self):
        log = self.log(disposition("r1.f1", sha=self.head))
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)

    def test_a_sha_at_or_before_the_base_is_not_the_change(self):
        log = self.log(disposition("r1.f1", sha=self.base))
        out = self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("not part of the change", out.stderr)

    def test_without_a_base_a_sha_reachable_from_the_head_passes(self):
        log = self.log(disposition("r1.f1", sha=self.root))
        self.assertEqual(self.run_check("--head", self.head, "--repo", str(self.repo), log).returncode, 0)

    def test_a_fixed_disposition_with_neither_field_is_refused_even_without_a_head(self):
        log = self.log(disposition("r1.f1"))
        out = self.run_check(log)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("neither a sha nor an artifact", out.stderr)

    def test_without_a_head_only_the_shape_is_checked(self):
        log = self.log(disposition("r1.f1", sha=OUTSIDE))
        self.assertEqual(self.run_check(log).returncode, 0)

    def test_the_latest_disposition_wins_a_corrected_fixed_passes(self):
        log = self.log(
            disposition("r1.f1", sha=OUTSIDE),
            disposition("r1.f1", sha=OUTSIDE, artifact="PROJ-123"),
        )
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)

    def test_the_latest_disposition_wins_a_later_rejected_passes(self):
        log = self.log(
            disposition("r1.f1", sha=OUTSIDE),
            json.dumps({"event": "disposition", "at": "t", "id": "r1.f1", "outcome": "rejected", "reason": "the triage test it failed"}),
        )
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)

    def test_the_latest_disposition_wins_a_later_sha_only_fixed_fails(self):
        log = self.log(
            disposition("r1.f1", artifact="PROJ-123"),
            disposition("r1.f1", sha=OUTSIDE),
        )
        out = self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("r1.f1", out.stderr)

    def test_other_events_and_other_fields_are_ignored(self):
        log = self.log(
            json.dumps({"event": "round", "at": "t", "round": 1, "review_round": 1, "stage": "diff",
                        "verdict": "fail", "head": self.head, "reviewer": "r", "session": "s"}),
            json.dumps({"event": "disposition", "at": "t", "id": "r1.f1", "outcome": "rejected", "reason": "the triage test it failed"}),
            json.dumps({"event": "disposition", "at": "t", "id": "r1.f2", "outcome": "residual", "accepted_by": "who"}),
        )
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)

    def test_a_damaged_line_is_warned_about_with_its_line_number(self):
        log = self.log(
            disposition("r1.f1", artifact="PROJ-123"),
            "{not json",
        )
        out = self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("warning", out.stderr)
        self.assertIn("findings.jsonl:2 is not valid JSON", out.stderr)

    def test_stdin_is_read_when_the_log_is_a_dash(self):
        text = disposition("r1.f1", sha=OUTSIDE) + "\n"
        out = subprocess.run([sys.executable, str(SCRIPT), "--head", self.head, "--base", self.base,
                              "--repo", str(self.repo), "-"],
                             capture_output=True, text=True, timeout=30, input=text,
                             env=dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog))
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_an_unresolvable_head_is_an_error(self):
        log = self.log(disposition("r1.f1", sha=OUTSIDE))
        out = self.run_check("--head", "deadbeef", "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 2, out.stderr)
    # A rebase, amend, squash or force-push removes the sha a driver recorded while the fix stays in the change.
    # The scratch history: root -> base -> head (the setUp one). Each case builds a rewritten branch beside it.

    def commit_file(self, name, text, message):
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def run_rewritten(self, sha, head, base):
        log = self.log(disposition("r1.f1", sha=sha))
        return self.run_check("--head", head, "--base", base, "--repo", str(self.repo), log)

    def fix_on_a_branch(self):
        """base -> fix (touches g only), then the branch is rewritten three ways by the tests."""
        self.git("checkout", "-q", "-b", "work", self.base)
        return self.commit_file("g", "fix\n", "the fix")

    def test_a_sha_a_rebase_removed_passes_when_its_change_is_in_the_head(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "moved", self.head)  # the target branch moved on: head is the new base
        new_base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("cherry-pick", fix)
        rebased = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(fix, rebased)
        out = self.run_rewritten(fix, rebased, new_base)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no longer reachable from the head", out.stdout)
        self.assertIn("r1.f1", out.stdout)

    def test_a_sha_an_amend_removed_passes(self):
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "the fix, reworded")
        amended = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(fix, amended)
        self.assertEqual(self.run_rewritten(fix, amended, self.base).returncode, 0)

    @unittest.skipUnless(MERGE_TREE_WRITE_TREE, "the content rule needs git 2.40 (merge-tree --write-tree)")
    def test_a_sha_a_squash_folded_into_a_larger_commit_passes(self):
        fix = self.fix_on_a_branch()
        self.commit_file("h", "more\n", "more work")
        self.git("reset", "-q", "--soft", self.base)
        self.git("commit", "-qm", "squashed")
        squashed = self.git("rev-parse", "HEAD").stdout.strip()
        out = self.run_rewritten(fix, squashed, self.base)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_sha_whose_fix_a_later_commit_reverted_is_still_refused(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "other", self.base)
        self.commit_file("g", "another fix\n", "a different fix")
        self.git("revert", "--no-edit", "HEAD")
        reverted = self.git("rev-parse", "HEAD").stdout.strip()
        out = self.run_rewritten(fix, reverted, self.base)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("not an ancestor of the head", out.stderr)
        self.assertIn("record the sha of the commit in base..head that carries it", out.stderr)

    def test_a_sha_whose_lines_a_later_commit_edited_again_is_still_refused(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "other", self.base)
        self.commit_file("g", "another fix\n", "a different fix")
        edited = self.commit_file("g", "fix, then reworked\n", "rework")
        out = self.run_rewritten(fix, edited, self.base)
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_a_sha_whose_change_is_already_in_the_base_is_not_the_change(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "other", self.base)
        in_base = self.commit_file("g", "fix\n", "the same fix, landed on the target branch")
        head = self.commit_file("h", "unrelated\n", "unrelated work")
        out = self.run_rewritten(fix, head, in_base)
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_an_unrelated_commit_outside_the_change_is_refused(self):
        stranger = self.fix_on_a_branch()  # never reaches the head below
        out = self.run_rewritten(stranger, self.head, self.base)
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_without_a_base_a_removed_sha_is_still_refused(self):
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "reworded")
        amended = self.git("rev-parse", "HEAD").stdout.strip()
        log = self.log(disposition("r1.f1", sha=fix))
        out = self.run_check("--head", amended, "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_a_merge_commit_sha_is_never_mapped(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "side", self.base)
        self.commit_file("k", "side\n", "side")
        self.git("merge", "-q", "--no-ff", "-m", "merge", fix)
        merge = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "-q", "-b", "squashed", self.base)
        self.git("merge", "-q", "--squash", merge)
        self.git("commit", "-qm", "squashed")
        squashed = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.run_rewritten(merge, squashed, self.base).returncode, 1)

    # A reword keeps the code and changes only the message, so the commit's tree and its parent's tree stay the same.
    # Naming the old sha must keep passing, even when a later commit edited the same lines (the merge test cannot say that).

    def reworded_then_edited(self):
        """base -> fix (g) -> reworded fix -> a later commit that edits g again. Returns (old fix sha, reworded sha, head)."""
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "the fix, reworded")
        reworded = self.git("rev-parse", "HEAD").stdout.strip()
        head = self.commit_file("g", "fix, then reworked\n", "rework")
        return fix, reworded, head

    def test_a_reworded_fix_that_a_later_commit_edited_passes_and_names_the_carrier(self):
        fix, reworded, head = self.reworded_then_edited()
        out = self.run_rewritten(fix, head, self.base)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(reworded, out.stdout)
        self.assertIn("same change", out.stdout)

    def test_a_reworded_fix_logs_the_way_it_was_mapped_and_the_carrier(self):
        fix, reworded, head = self.reworded_then_edited()
        self.assertEqual(self.run_rewritten(fix, head, self.base).returncode, 0)
        (rec,) = self.run_records()
        self.assertEqual((rec["outcome"], rec["via"], rec["carrier"]), ("mapped-pass", "patch-id", reworded))

    def test_a_plain_rebase_is_logged_as_mapped_by_patch_id(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "moved", self.head)
        new_base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("cherry-pick", fix)
        rebased = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.run_rewritten(fix, rebased, new_base).returncode, 0)
        (rec,) = self.run_records()
        self.assertEqual((rec["via"], rec["carrier"]), ("patch-id", rebased))

    @unittest.skipUnless(MERGE_TREE_WRITE_TREE, "the content rule needs git 2.40 (merge-tree --write-tree)")
    def test_a_squash_is_logged_as_mapped_by_content(self):
        fix = self.fix_on_a_branch()
        self.commit_file("h", "more\n", "more work")
        self.git("reset", "-q", "--soft", self.base)
        self.git("commit", "-qm", "squashed")
        squashed = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.run_rewritten(fix, squashed, self.base).returncode, 0)
        (rec,) = self.run_records()
        self.assertEqual((rec["via"], rec["carrier"]), ("content", ""))

    # The past mistake: a branch was rebased onto a target that had moved (so the fix sits on another parent tree), and
    # later commits of the branch edited the fix's lines again. Neither the same-tree test nor a three-way merge could
    # place the old sha; the diff is the same, so its patch-id finds the commit that carries it.

    def rebased_onto_a_moved_base_then_edited(self):
        """base -> fix (g). The target moves on (k). The fix is rebased onto it, and a later commit edits g again."""
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "moved", self.base)
        new_base = self.commit_file("k", "the target moved on\n", "unrelated work on the target")
        self.git("cherry-pick", fix)
        rebased = self.git("rev-parse", "HEAD").stdout.strip()
        head = self.commit_file("g", "fix, then reworked\n", "rework")
        return fix, rebased, new_base, head

    def test_a_fix_rebased_onto_a_moved_base_and_edited_again_passes_and_names_the_carrier(self):
        fix, rebased, new_base, head = self.rebased_onto_a_moved_base_then_edited()
        out = self.run_rewritten(fix, head, new_base)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(rebased, out.stdout)
        (rec,) = self.run_records()
        self.assertEqual((rec["outcome"], rec["via"], rec["carrier"]), ("mapped-pass", "patch-id", rebased))

    def test_a_rebased_fix_passes_when_the_branch_is_rebased_again(self):
        # The log names the first sha; the head holds the second rebase of it. The sha of the first rebase passes too.
        fix, rebased, new_base, head = self.rebased_onto_a_moved_base_then_edited()
        self.git("checkout", "-q", "-b", "moved-again", new_base)
        newer_base = self.commit_file("m", "moved again\n", "more work on the target")
        self.git("cherry-pick", rebased)
        self.git("cherry-pick", head)
        newest = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.run_rewritten(fix, newest, newer_base).returncode, 0)
        self.assertEqual(self.run_rewritten(rebased, newest, newer_base).returncode, 0)

    def test_a_different_patch_on_the_moved_base_is_still_refused(self):
        fix = self.fix_on_a_branch()
        self.git("checkout", "-q", "-b", "moved", self.base)
        new_base = self.commit_file("k", "the target moved on\n", "unrelated work on the target")
        self.commit_file("g", "another fix\n", "a different fix")
        head = self.commit_file("g", "another fix, reworked\n", "rework")
        self.assertEqual(self.run_rewritten(fix, head, new_base).returncode, 1)

    def test_a_merge_commit_the_rebase_removed_is_not_mapped_to_an_older_commit(self):
        # `git log -1 --max-parents=1 <merge>` skips the merge and answers for the newest single-parent commit before it,
        # which here is the fix itself, rebased into the head: the merge must not take that commit's patch-id.
        self.git("checkout", "-q", "-b", "work", self.base)
        self.commit_file("g", "fix\n", "the fix")
        self.git("checkout", "-q", "-b", "target", self.base)
        new_base = self.commit_file("k", "the target moved on\n", "unrelated work on the target")
        self.git("checkout", "-q", "work")
        self.git("merge", "-q", "--no-edit", "target")
        merge = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("rebase", "-q", "target")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertNotIn(merge, self.git("rev-list", "target..HEAD").stdout)
        out = self.run_rewritten(merge, head, new_base)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertNotIn("makes the same change", out.stdout)

    def test_a_root_commit_with_the_same_diff_as_a_commit_of_the_change_is_not_mapped(self):
        fix = self.fix_on_a_branch()  # adds g: "fix"
        self.git("checkout", "-q", "--orphan", "alone")
        self.git("rm", "-rfq", ".")
        root = self.commit_file("g", "fix\n", "a root commit that adds the same file")
        self.assertEqual(self.git("rev-list", "--parents", "-n", "1", root).stdout.split(), [root])
        self.assertEqual(self.run_rewritten(root, fix, self.base).returncode, 1)

    def test_a_fix_whose_whitespace_changed_in_the_rebase_is_not_the_same_change(self):
        self.git("checkout", "-q", "-b", "work", self.base)
        fix = self.commit_file("g", "if x:\n    y()\n", "the fix")
        self.git("checkout", "-q", "-b", "moved", self.base)
        new_base = self.commit_file("k", "the target moved on\n", "unrelated work on the target")
        self.commit_file("g", "if x:\ny()\n", "the fix, reindented")
        head = self.commit_file("g", "if x:\ny()  # reworked\n", "rework")
        self.assertEqual(self.run_rewritten(fix, head, new_base).returncode, 1)

    def test_the_no_commit_refusal_says_the_sha_may_belong_to_another_repo(self):
        out = self.run_rewritten(OUTSIDE, self.head, self.base)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("another repo", out.stderr)

    def test_a_reworded_fix_that_a_later_commit_reverted_passes_as_the_unreworded_one_does(self):
        # Parity with a sha on the branch: the check asks whether the fix is among the reviewed commits, not whether it survived.
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "the fix, reworded")
        self.git("revert", "--no-edit", "HEAD")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.run_rewritten(fix, head, self.base).returncode, 0)
        self.git("checkout", "-q", "-b", "same-sha", self.base)
        kept = self.commit_file("g", "fix\n", "the fix")
        self.git("revert", "--no-edit", "HEAD")
        self.assertEqual(self.run_rewritten(kept, self.git("rev-parse", "HEAD").stdout.strip(), self.base).returncode, 0)

    def test_a_reworded_fix_without_a_base_is_still_refused(self):
        fix, reworded, head = self.reworded_then_edited()
        log = self.log(disposition("r1.f1", sha=fix))
        self.assertEqual(self.run_check("--head", head, "--repo", str(self.repo), log).returncode, 1)

    def test_a_reworded_fix_whose_reword_is_at_or_before_the_base_is_refused(self):
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "the fix, reworded")
        reworded = self.git("rev-parse", "HEAD").stdout.strip()
        head = self.commit_file("h", "unrelated\n", "unrelated work")
        out = self.run_rewritten(fix, head, reworded)
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_a_commit_that_only_reaches_a_branch_commits_tree_from_another_parent_is_refused(self):
        # S turns f from "mid" to "base": its tree equals the tree of the branch commit `base`, but it is not that change.
        self.git("checkout", "-q", "-b", "other", self.root)
        self.commit_file("f", "mid\n", "mid")
        stranger = self.commit_file("f", "base\n", "back to base")
        out = self.run_rewritten(stranger, self.head, self.root)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("not an ancestor of the head", out.stderr)

    def test_a_revert_of_a_branch_commit_is_not_that_commits_change(self):
        # The revert's tree is the tree before the fix, which a branch commit has too; the parent trees differ.
        self.git("checkout", "-q", "-b", "other", self.head)
        self.git("revert", "--no-edit", "HEAD")
        revert = self.git("rev-parse", "HEAD").stdout.strip()
        out = self.run_rewritten(revert, self.head, self.root)
        self.assertEqual(out.returncode, 1, out.stderr)

    def test_an_empty_commit_is_never_the_same_change_as_another_empty_commit(self):
        self.git("checkout", "-q", "-b", "work", self.base)
        self.git("commit", "-q", "--allow-empty", "-m", "empty one")
        empty = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "-q", "-b", "other", self.base)
        self.git("commit", "-q", "--allow-empty", "-m", "empty two")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(self.run_rewritten(empty, head, self.base).returncode, 1)

    # The run log: a mapped pass turns a refusal into a pass, so each one leaves a JSON line that survives the terminal.

    def test_a_mapped_pass_writes_one_log_line_naming_item_finding_sha_and_head(self):
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "reworded")
        amended = self.git("rev-parse", "HEAD").stdout.strip()
        out = self.run_rewritten(fix, amended, self.base)
        self.assertEqual(out.returncode, 0, out.stderr)
        (rec,) = self.run_records()
        self.assertEqual(rec["tool"], "disposition-check")
        self.assertEqual(rec["outcome"], "mapped-pass")
        self.assertEqual(rec["item"], os.path.basename(self.tmp))
        self.assertEqual((rec["finding"], rec["sha"], rec["head"]), ("r1.f1", fix, amended))
        self.assertEqual(rec["base"], self.base)
        self.assertRegex(rec["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_refusal_writes_one_log_line_with_its_reason(self):
        log = self.log(disposition("r1.f1", sha=OUTSIDE), disposition("r1.f2"))
        out = self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log)
        self.assertEqual(out.returncode, 1, out.stderr)
        by_finding = {r["finding"]: r for r in self.run_records()}
        self.assertEqual({r["outcome"] for r in by_finding.values()}, {"refused"})
        self.assertIn("no commit", by_finding["r1.f1"]["reason"])
        self.assertEqual(by_finding["r1.f2"]["reason"], "no-sha-no-artifact")

    def test_a_pass_without_mapping_writes_no_log_line(self):
        log = self.log(disposition("r1.f1", sha=self.head), disposition("r1.f2", artifact="PROJ-1"))
        self.assertEqual(self.run_check("--head", self.head, "--base", self.base, "--repo", str(self.repo), log).returncode, 0)
        self.assertEqual(self.run_records(), [])

    def test_no_log_writes_nothing_and_an_unwritable_log_never_changes_the_result(self):
        fix = self.fix_on_a_branch()
        self.git("commit", "-q", "--amend", "-m", "reworded")
        amended = self.git("rev-parse", "HEAD").stdout.strip()
        log = self.log(disposition("r1.f1", sha=fix))
        args = ("--head", amended, "--base", self.base, "--repo", str(self.repo))
        self.assertEqual(self.run_check(*args, "--no-log", log).returncode, 0)
        self.assertEqual(self.run_records(), [])
        blocked = Path(self.tmp) / "blocked"
        blocked.write_text("a file, not a folder\n")
        self.assertEqual(self.run_check(*args, "--log", str(blocked / "log.jsonl"), log).returncode, 0)

    def test_the_usage_line_names_the_log_flags(self):
        out = self.run_check()
        self.assertEqual(out.returncode, 2)
        self.assertIn("[--log FILE | --no-log]", out.stderr)

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.run_check().returncode, 2)
        self.assertEqual(self.run_check("--repo", "/nonexistent", "--head", self.head, "x.jsonl").returncode, 2)


class Sweep(Scratch):
    """A finding that names three files was fixed in those three files while fifty more kept the same text (the class the
    sweep covers). The reviewer's saved return holds the search for the whole class; the check runs it at the head."""

    OLD = "tool --legacy-run tests/x"
    NEW = "tool tests/x/test_a.py"
    _seed_tmp = None
    _seed_repo = None
    _seed_shas = None

    @classmethod
    def setUpClass(cls):
        if old_suite.OLD:
            return
        cls._seed_tmp = tempfile.mkdtemp(prefix="disp-sweep-seed-")
        cls.addClassCleanup(shutil.rmtree, cls._seed_tmp, True)
        repo = Path(cls._seed_tmp) / "repo"
        (repo / "docs").mkdir(parents=True)
        (repo / "tests/x").mkdir(parents=True)
        def g(*args):
            return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30, check=True)
        g("init", "-q", ".")
        g("config", "user.email", "test@example.invalid")
        g("config", "user.name", "test")
        (repo / "docs/a.md").write_text("run: %s\n" % cls.OLD)
        (repo / "tests/x/test_a.py").write_text('"""Run: %s"""\n' % cls.OLD)
        (repo / "tests/x/guard.py").write_text('REFUSED = "%s"\n' % cls.OLD)
        g("add", "-A")
        g("commit", "-qm", "base")
        base_sha = g("rev-parse", "HEAD").stdout.strip()
        (repo / "docs/a.md").write_text("run: %s\n" % cls.NEW)
        g("commit", "-qam", "fix the named doc")
        partial_sha = g("rev-parse", "HEAD").stdout.strip()
        (repo / "tests/x/test_a.py").write_text('"""Run: %s"""\n' % cls.NEW)
        g("commit", "-qam", "fix the rest of the class")
        head_sha = g("rev-parse", "HEAD").stdout.strip()
        g("checkout", "-q", "-b", "touching", base_sha)
        (repo / "tests/x/test_a.py").write_text('"""Run: %s"""\n# edited, the old form stays\n' % cls.OLD)
        g("commit", "-qam", "edit the file but leave the old form in it")
        touching_sha = g("rev-parse", "HEAD").stdout.strip()
        g("checkout", "-q", "--detach", head_sha)
        cls._seed_repo = repo
        cls._seed_shas = (base_sha, partial_sha, head_sha, touching_sha)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.runlog = str(Path(self.tmp) / "run-log" / "log.jsonl")
        self.repo = Path(self.tmp) / "repo"
        if self._seed_repo is not None:
            gitcopy.copytree(self._seed_repo, self.repo)
            self.base, self.partial, self.head, self.touching = self._seed_shas
        else:
            (self.repo / "docs").mkdir(parents=True)
            (self.repo / "tests/x").mkdir(parents=True)
            self.git("init", "-q", ".")
            self.git("config", "user.email", "test@example.invalid")
            self.git("config", "user.name", "test")
            (self.repo / "docs/a.md").write_text("run: %s\n" % self.OLD)
            (self.repo / "tests/x/test_a.py").write_text('"""Run: %s"""\n' % self.OLD)
            (self.repo / "tests/x/guard.py").write_text('REFUSED = "%s"\n' % self.OLD)
            self.git("add", "-A")
            self.git("commit", "-qm", "base")
            self.base = self.git("rev-parse", "HEAD").stdout.strip()
            # the fix covers the file the finding named, not the class
            (self.repo / "docs/a.md").write_text("run: %s\n" % self.NEW)
            self.git("commit", "-qam", "fix the named doc")
            self.partial = self.git("rev-parse", "HEAD").stdout.strip()
            (self.repo / "tests/x/test_a.py").write_text('"""Run: %s"""\n' % self.NEW)
            self.git("commit", "-qam", "fix the rest of the class")
            self.head = self.git("rev-parse", "HEAD").stdout.strip()
            self.git("checkout", "-q", "-b", "touching", self.base)
            (self.repo / "tests/x/test_a.py").write_text('"""Run: %s"""\n# edited, the old form stays\n' % self.OLD)
            self.git("commit", "-qam", "edit the file but leave the old form in it")
            self.touching = self.git("rev-parse", "HEAD").stdout.strip()
            self.git("checkout", "-q", "--detach", self.head)
        self.item = Path(self.tmp) / "item#1"
        (self.item / "round-1").mkdir(parents=True)

    def return_with(self, **finding):
        body = {"id": "docs-name-old-form", "severity": "blocking", "text": "t"}
        body.update(finding)
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings_schema": 1, "findings": [body]}))

    def sweep(self, **kw):
        # scope "repo": the change itself makes the old form wrong wherever it stands, so untouched files count too
        sweep = {"pattern": "tool --legacy-run [^ ]+", "paths": ["docs", "tests", ":!tests/x/guard.py"], "scope": "repo"}
        sweep.update(kw)
        return sweep

    def log_fixed(self, **kw):
        path = self.item / "findings.jsonl"
        path.write_text(disposition("r1.docs-name-old-form", artifact="the docs", **kw) + "\n")
        return str(path)

    def check(self, head, *extra):
        return self.run_check("--head", head, "--base", self.base, "--repo", str(self.repo), *extra, self.log_fixed())

    def test_a_fix_that_left_the_class_behind_is_refused_with_the_search_and_its_lines(self):
        self.return_with(sweep=self.sweep())
        out = self.check(self.partial)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("r1.docs-name-old-form is fixed, but its sweep still finds 1 line", out.stderr)
        self.assertIn("tests/x/test_a.py:1:", out.stderr)
        self.assertIn("git grep -n -E -e", out.stderr)
        self.assertIn("':!tests/x/guard.py'", out.stderr)  # quoted, so the printed search can be pasted

    def test_the_same_finding_passes_once_the_class_is_fixed(self):
        self.return_with(sweep=self.sweep())
        self.assertEqual(self.check(self.head).returncode, 0)

    def test_a_pathspec_exclude_keeps_a_wanted_match_out(self):
        self.return_with(sweep=self.sweep(paths=["docs", "tests"]))
        self.assertEqual(self.check(self.head).returncode, 1)  # guard.py names the old form on purpose, and is not excluded

    def test_a_finding_with_no_sweep_is_not_swept(self):
        self.return_with()
        self.assertEqual(self.check(self.partial).returncode, 0)

    def test_without_a_head_nothing_is_swept(self):
        self.return_with(sweep=self.sweep())
        self.assertEqual(self.run_check(self.log_fixed()).returncode, 0)

    def test_a_malformed_sweep_warns_and_is_not_run(self):
        for bad in ({"pattern": ""}, {"pattern": "x", "paths": "docs"}, "a string", {"paths": []}):
            self.return_with(sweep=bad)
            out = self.check(self.partial)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("is not {", out.stderr)

    def test_a_finding_that_is_not_fixed_is_not_swept(self):
        self.return_with(sweep=self.sweep())
        log = self.item / "findings.jsonl"
        log.write_text(disposition("r1.docs-name-old-form", outcome="rejected", reason="out of scope") + "\n")
        self.assertEqual(self.run_check("--head", self.partial, "--repo", str(self.repo), str(log)).returncode, 0)

    def test_a_search_that_cannot_run_warns_and_refuses_nothing_at_re_review_too(self):
        self.return_with(sweep=self.sweep(pattern="("))
        out = self.check(self.partial)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("the sweep could not run, so nothing is refused", out.stderr)
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in self.run_records()], [("sweep-not-run", "search-failed", "files-search")])

    def test_a_search_that_cannot_run_warns_the_same_way_in_sweep_only(self):
        self.return_with(sweep=self.sweep(pattern="("))
        out = self.run_check("--sweep-only", "--item-dir", str(self.item), "--finding", "r1.docs-name-old-form", "--repo", str(self.repo),
                             "--base", self.base, "--head", self.partial)
        self.assertEqual(out.returncode, 2, out.stderr)  # not run: never the refusal's 10, never a crash's 1
        self.assertIn("the sweep could not run, so nothing is refused", out.stderr)
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in self.run_records()], [("sweep-not-run", "search-failed", "files-search")])

    def test_the_description_is_swept_at_re_review_too_and_a_bad_description_flag_is_malformed(self):
        self.return_with(sweep=self.sweep(paths=["docs"]))
        (self.item / "body.src.md").write_text("see the old form: tool --legacy-run tests/x\n")
        out = self.check(self.head)  # the repo is whole at head; the description is not
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("body.src.md:1:see the old form", out.stderr)
        self.return_with(sweep=self.sweep(description="yes"))
        out = self.check(self.head)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("is not {", out.stderr)

    def test_sweep_only_checks_one_finding_before_its_disposition_is_written(self):
        self.return_with(sweep=self.sweep())
        args = ("--sweep-only", "--item-dir", str(self.item), "--finding", "r1.docs-name-old-form", "--repo", str(self.repo), "--base", self.base)
        self.assertEqual(self.run_check(*args, "--head", self.partial).returncode, 10)  # its own code: a crash exits 1 and never reads as this
        self.assertEqual(self.run_check(*args, "--head", self.head).returncode, 0)
        self.assertEqual(self.run_check("--sweep-only", "--head", self.head).returncode, 2)

    def test_the_break_glass_skips_the_search_and_logs_the_skip(self):
        self.return_with(sweep=self.sweep())
        env = dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog, DISPOSITION_CHECK_SWEEP="off")
        done = subprocess.run([sys.executable, str(SCRIPT), "--head", self.partial, "--repo", str(self.repo), self.log_fixed()],
                              capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([r["outcome"] for r in self.run_records()], ["sweep-skipped"])

    def test_by_default_old_matches_in_files_the_change_never_touched_are_reported_not_refused(self):
        self.return_with(sweep=self.sweep(scope="change"))
        out = self.check(self.partial)  # partial touches docs/a.md only; tests/x/test_a.py held the old form before the change
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("reported, not refused", out.stderr)
        self.assertIn("tests/x/test_a.py:1:", out.stderr)
        self.assertEqual(self.run_records()[0]["outcome"], "sweep-pass")
        self.assertEqual(self.run_records()[0]["outside"], 1)

    def test_by_default_a_match_left_in_a_file_the_change_touched_is_refused(self):
        self.return_with(sweep=self.sweep(scope="change"))
        out = self.check(self.touching)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("its sweep still finds 1 line(s)", out.stderr)  # test_a.py; docs/a.md is untouched and only reported
        self.assertIn("tests/x/test_a.py:1:", out.stderr)

    def test_scope_repo_refuses_the_same_old_match_in_a_file_the_change_never_touched(self):
        self.return_with(sweep=self.sweep(scope="repo"))
        self.assertEqual(self.check(self.partial).returncode, 1)

    def test_no_scope_means_change(self):
        sweep = self.sweep()
        del sweep["scope"]
        self.return_with(sweep=sweep)
        self.assertEqual(self.check(self.partial).returncode, 0)

    def test_an_unknown_scope_is_malformed_and_not_run(self):
        self.return_with(sweep=self.sweep(scope="everywhere"))
        out = self.check(self.partial)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("is not {", out.stderr)

    def fake_git_that_hangs(self):
        bin_dir = Path(self.tmp) / "hang"
        bin_dir.mkdir()
        (bin_dir / "git").write_text("#!/bin/sh\nexec sleep 30\n")
        (bin_dir / "git").chmod(0o755)
        return dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog, DISPOSITION_CHECK_GIT_TIMEOUT="1", PATH="%s:%s" % (bin_dir, os.environ["PATH"]))

    def sweep_only_args(self):
        return [sys.executable, str(SCRIPT), "--sweep-only", "--item-dir", str(self.item), "--finding", "r1.docs-name-old-form",
                "--repo", str(self.repo), "--head", self.partial]

    def test_a_git_that_hangs_is_not_a_refusal_it_exits_2_and_is_logged_as_not_run(self):
        self.return_with(sweep=self.sweep())
        done = subprocess.run(self.sweep_only_args(), capture_output=True, text=True, timeout=60, env=self.fake_git_that_hangs())
        self.assertEqual(done.returncode, 2, done.stderr)  # not 10 (a refusal) and not 1 (what a crash exits)
        self.assertNotIn("Traceback", done.stderr)
        records = self.run_records()
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in records], [("sweep-not-run", "head-unresolved", "head")])  # the first git it runs is the one that resolves the head
        self.assertIn("timed out", records[0]["reason"])

    def test_a_git_that_is_not_there_is_not_a_refusal_either(self):
        self.return_with(sweep=self.sweep())
        env = dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog, PATH="/nonexistent")
        done = subprocess.run(self.sweep_only_args(), capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in self.run_records()], [("sweep-not-run", "head-unresolved", "head")])

    def test_the_break_glass_logs_a_skip_only_for_a_finding_that_has_a_sweep(self):
        env = dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog, DISPOSITION_CHECK_SWEEP="off")
        self.return_with()  # no sweep
        done = subprocess.run([sys.executable, str(SCRIPT), "--head", self.partial, "--repo", str(self.repo), self.log_fixed()], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.run_records(), [])

    def test_every_search_that_ran_is_logged_so_refusals_can_be_counted_against_passes(self):
        self.return_with(sweep=self.sweep())
        self.check(self.partial)
        self.check(self.head)
        records = self.run_records()
        self.assertEqual([r["outcome"] for r in records], ["sweep-refused", "sweep-pass"])
        self.assertEqual(records[0]["hits"], 1)
        self.assertEqual(records[0]["finding"], "r1.docs-name-old-form")


OLD_FORM = "tool --legacy-run tests/x"
GIT_STEPS_FAIL = {"head": "rev-parse --verify", "files": "grep -n", "description": "grep --no-index", "diff": "diff --name-only"}  # FAKE_GIT_FAIL: the git command the shim fails


def a_sweep(**kw):
    return {"pattern": "tool --legacy-run", "paths": ["*.md"], **kw}


def way_out(outcome, cause, step=None, **more):
    """What a row asserts about its one log line. A sweep that did not run names its step too: the line says where it stopped."""
    return {"outcome": outcome, "cause": cause, **({"step": step} if step else {}), **more}


_invalid = way_out("sweep-not-run", "spec-invalid", "spec", head="")
# Every way out of the sweep, run through the real CLI: name, sweep, description source, env, exit, the fields the one log line must have.
# Env `VIA=review-log` runs the check over a review log (no head given) instead of `--sweep-only`. `FAKE_GIT_FAIL` names a git command to fail.
# SweepEveryExit reads the script and fails when an exit it finds has no row here: a new way out must come with its row.
SWEEP_WAYS_OUT = [
    ("refused by a line in a file the pull request touches", a_sweep(pattern="fixed"), None, {}, 10,
     way_out("sweep-refused", "files", sources={"files": 1, "description": 0}, hits=1, description_hits=0, description="missing")),
    ("refused by a line in the description alone", a_sweep(), "see %s\n" % OLD_FORM, {}, 10,
     way_out("sweep-refused", "description", sources={"files": 0, "description": 1}, hits=0, description_hits=1, description="searched")),
    ("refused by both", a_sweep(pattern="fixed|legacy"), "legacy form\n", {}, 10,
     way_out("sweep-refused", "files+description", sources={"files": 1, "description": 1})),
    ("passed, description searched and clean, a match elsewhere only reported", a_sweep(), "clean\n", {}, 0,
     way_out("sweep-pass", "outside-only", sources={"files": 0, "description": 0}, description="searched", outside=1)),
    ("passed, nothing matches", a_sweep(pattern="no such text anywhere"), "clean\n", {}, 0,
     way_out("sweep-pass", "clean", sources={"files": 0, "description": 0}, outside=0)),
    ("passed, description opted out", a_sweep(description=False), "see %s\n" % OLD_FORM, {}, 0,
     way_out("sweep-pass", "outside-only", description="opted-out", description_hits=0)),
    ("passed, no description saved", a_sweep(), None, {}, 0,
     {"outcome": "sweep-pass", "description": "missing"}),
    ("skipped by the off switch", a_sweep(), None, {"DISPOSITION_CHECK_SWEEP": "off"}, 0,
     way_out("sweep-skipped", "env-off", reason="DISPOSITION_CHECK_SWEEP=off")),
    ("not run, no head given to a review log", a_sweep(), None, {"VIA": "review-log"}, 0,
     way_out("sweep-not-run", "no-head", "head", head="")),
    ("not run, the pull request cannot be read", a_sweep(), None, {"FAKE_GH_FAIL": "1"}, 2,
     way_out("sweep-not-run", "head-unresolved", "head", reason="gh pr view 7 --repo owner/sweeprepo failed: gh: no such pull request")),
    ("not run, git cannot resolve the head the pull request names", a_sweep(), None, {"FAKE_GIT_FAIL": GIT_STEPS_FAIL["head"]}, 2,
     way_out("sweep-not-run", "head-unresolved", "head", head="")),
    ("not run, the file search fails", a_sweep(), None, {"FAKE_GIT_FAIL": GIT_STEPS_FAIL["files"]}, 2,
     way_out("sweep-not-run", "search-failed", "files-search")),
    ("not run, the description search fails", a_sweep(), "see %s\n" % OLD_FORM, {"FAKE_GIT_FAIL": GIT_STEPS_FAIL["description"]}, 2,
     way_out("sweep-not-run", "search-failed", "description-search")),
    ("not run, the base branch cannot be fetched", a_sweep(pattern="fixed"), None, {"FAKE_GH_BASE": "no-such-branch"}, 2,
     way_out("sweep-not-run", "base-unresolved", "base")),
    ("not run, the diff against the base fails", a_sweep(pattern="fixed"), None, {"FAKE_GIT_FAIL": GIT_STEPS_FAIL["diff"]}, 2,
     way_out("sweep-not-run", "diff-failed", "diff")),
    ("not run, description flag is a string", a_sweep(description="false"), None, {}, 2, _invalid),
    ("not run, scope is not change or repo", a_sweep(scope="changes"), None, {}, 2, _invalid),
    ("not run, paths is a string", a_sweep(paths="*.md"), None, {}, 2, _invalid),
    ("not run, blank pattern", a_sweep(pattern="  "), None, {}, 2, _invalid),
    ("not run, sweep is not an object", None, None, {}, 2, _invalid),
    ("not run, the saved return will not load", "raw:{not json", None, {}, 2,
     way_out("sweep-not-run", "spec-unreadable", "spec", head="")),
]
# The guard around the whole decision: a crash or an interrupt, one line each. Run in-process (a crash cannot be asked of the CLI).
GUARD_WAYS_OUT = [("crash", lambda: RuntimeError("boom"), None), ("interrupted", KeyboardInterrupt, KeyboardInterrupt), ("interrupted", lambda: SystemExit(3), SystemExit)]


class SweepOfPullRequest(Scratch):
    """A fix recorded with an artifact and no sha is swept at the pull request's head, not at what the driver has checked out."""

    OLD = "tool --legacy-run tests/x"
    _seed_tmp = None
    _seed_pr_head = None

    @classmethod
    def setUpClass(cls):
        if old_suite.OLD:
            return
        cls._seed_tmp = tempfile.mkdtemp(prefix="disp-pr-seed-")
        cls.addClassCleanup(shutil.rmtree, cls._seed_tmp, True)
        remote = Path(cls._seed_tmp) / "owner" / "sweeprepo.git"
        remote.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        repo = Path(cls._seed_tmp) / "checkout"
        repo.mkdir()
        def g(*args):
            return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30, check=True)
        g("init", "-q", "-b", "main", ".")
        g("config", "user.email", "test@example.invalid")
        g("config", "user.name", "test")
        g("remote", "add", "origin", str(remote))
        (repo / "a.md").write_text("run: %s\n" % cls.OLD)
        (repo / "other.md").write_text("an old doc: %s\n" % cls.OLD)
        g("add", "-A")
        g("commit", "-qm", "main still holds the old form")
        g("push", "-q", "origin", "main")
        g("checkout", "-q", "-b", "fix")
        (repo / "a.md").write_text("fixed\n")
        g("commit", "-qam", "the pull request fixes it")
        cls._seed_pr_head = g("rev-parse", "HEAD").stdout.strip()
        g("push", "-q", "origin", "HEAD:refs/pull/7/head")
        g("checkout", "-q", "main")
        g("update-ref", "-d", "refs/heads/fix")
        g("reflog", "expire", "--expire=now", "--all")
        g("gc", "-q", "--prune=now")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.runlog = str(Path(self.tmp) / "run-log" / "log.jsonl")
        self.repo = Path(self.tmp) / "checkout"
        if self._seed_tmp is not None:
            gitcopy.copytree(Path(self._seed_tmp) / "owner", Path(self.tmp) / "owner")
            gitcopy.copytree(Path(self._seed_tmp) / "checkout", self.repo)
            cfg = self.repo / ".git/config"
            cfg.write_text(cfg.read_text().replace(self._seed_tmp, self.tmp))
            self.pr_head = self._seed_pr_head
        else:
            remote = Path(self.tmp) / "owner" / "sweeprepo.git"
            remote.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
            self.repo.mkdir()
            self.git("init", "-q", "-b", "main", ".")
            self.git("config", "user.email", "test@example.invalid")
            self.git("config", "user.name", "test")
            self.git("remote", "add", "origin", str(remote))
            (self.repo / "a.md").write_text("run: %s\n" % self.OLD)
            (self.repo / "other.md").write_text("an old doc: %s\n" % self.OLD)  # on main, and the pull request never touches it
            self.git("add", "-A")
            self.git("commit", "-qm", "main still holds the old form")
            self.git("push", "-q", "origin", "main")
            self.git("checkout", "-q", "-b", "fix")
            (self.repo / "a.md").write_text("fixed\n")
            self.git("commit", "-qam", "the pull request fixes it")
            self.pr_head = self.git("rev-parse", "HEAD").stdout.strip()
            self.git("push", "-q", "origin", "HEAD:refs/pull/7/head")
            self.git("checkout", "-q", "main")  # the driver sits on main
            self.git("update-ref", "-d", "refs/heads/fix")
            self.git("reflog", "expire", "--expire=now", "--all")
            self.git("gc", "-q", "--prune=now")  # the PR head is only on the remote
        self.item = Path(self.tmp) / "sweeprepo#7"
        (self.item / "round-1").mkdir(parents=True)
        sweep = {"pattern": "tool --legacy-run", "paths": ["*.md"]}
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [{"id": "old", "sweep": sweep}]}))
        self.bin = Path(self.tmp) / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text("""#!/bin/sh
# answers `gh pr view N --json headRefOid|baseRefName`; FAKE_GH_HEAD and FAKE_GH_BASE override the answers, FAKE_GH_FAIL fails every call
[ "$1 $2" = 'pr view' ] && [ -z "$FAKE_GH_FAIL" ] || { echo 'gh: no such pull request' >&2; exit 1; }
case "$*" in
  *baseRefName*) echo "${FAKE_GH_BASE:-main}" ;;
  *) echo "${FAKE_GH_HEAD:-%s}" ;;
esac
""" % self.pr_head)
        gh.chmod(0o755)
        git_shim = self.bin / "git"  # the real git, except that FAKE_GIT_FAIL="<subcommand> <first option>" fails that one command
        git_shim.write_text("""#!/bin/sh
# called as: git -C <repo> <subcommand> <option> ...
[ -n "$FAKE_GIT_FAIL" ] && case "$3 $4" in "$FAKE_GIT_FAIL"*) echo "fake git: $3 failed" >&2; exit 128 ;; esac
exec %s "$@"
""" % shutil.which("git"))
        git_shim.chmod(0o755)

    def sweep_only(self, *extra, item="sweeprepo#7", **env):
        item_dir = self.item if item == "sweeprepo#7" else Path(self.tmp) / item
        item_dir.mkdir(parents=True, exist_ok=True)
        if item != "sweeprepo#7":
            (item_dir / "round-1").mkdir(exist_ok=True)
            (item_dir / "round-1" / "findings.json").write_text((self.item / "round-1" / "findings.json").read_text())
        run_env = dict(os.environ, DISPOSITION_CHECK_LOG=self.runlog, PATH="%s:%s" % (self.bin, os.environ["PATH"]), **env)
        return inproc.run(SCRIPT, "--sweep-only", "--item-dir", str(item_dir), "--finding", "r1.old", "--repo", str(self.repo), *extra,
                          env=run_env, timeout=60, isolated=False)

    def test_a_driver_on_main_is_not_refused_for_main_the_pull_requests_head_is_swept(self):
        out = self.sweep_only()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([r["outcome"] for r in self.run_records()], ["sweep-pass"])
        self.assertEqual(self.run_records()[0]["head"], self.pr_head)

    def test_the_head_is_fetched_when_the_checkout_does_not_have_it(self):
        has = lambda: subprocess.run(["git", "-C", str(self.repo), "cat-file", "-e", self.pr_head], capture_output=True).returncode == 0
        self.assertFalse(has())
        self.assertEqual(self.sweep_only().returncode, 0)
        self.assertTrue(has())

    def test_a_pull_request_that_still_holds_the_old_form_is_refused(self):
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [
            {"id": "old", "sweep": {"pattern": "fixed", "paths": ["*.md"]}}]}))  # the head holds `fixed`, so a class it still matches
        out = self.sweep_only()
        self.assertEqual(out.returncode, 10, out.stderr)
        self.assertIn("a.md:1:fixed", out.stderr)

    def test_a_match_on_main_in_a_file_the_pull_request_never_touched_is_reported_not_refused(self):
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [
            {"id": "old", "sweep": {"pattern": "tool --legacy-run", "paths": ["*.md"]}}]}))
        out = self.sweep_only()  # the driver's own fix is whole; other.md held the old form before it
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("other.md:1:", out.stderr)
        self.assertIn("reported, not refused", out.stderr)
        self.assertEqual(self.run_records()[0]["outside"], 1)

    def test_the_break_glass_asks_neither_github_nor_the_remote_and_logs_one_skip(self):
        out = self.sweep_only(DISPOSITION_CHECK_SWEEP="off", FAKE_GH_FAIL="1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([r["outcome"] for r in self.run_records()], ["sweep-skipped"])
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [{"id": "old"}]}))
        self.run_records_reset()
        self.assertEqual(self.sweep_only(DISPOSITION_CHECK_SWEEP="off").returncode, 0)
        self.assertEqual(self.run_records(), [])

    def run_records_reset(self):
        Path(self.runlog).unlink(missing_ok=True)

    def main_moves_on_after_the_driver_last_fetched(self):
        """Main gains a commit adding the old form to pre.md, and the pull request is cut after it and touches only a.md. The driver's
        checkout has not fetched since: its origin/main is the commit before. Returns the pull request's head."""
        other = Path(self.tmp) / "other"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(Path(self.tmp) / "owner" / "sweeprepo.git"), str(other)], check=True)
        run = lambda *a: subprocess.run(["git", "-C", str(other), *a], capture_output=True, text=True, check=True).stdout.strip()
        run("config", "user.email", "test@example.invalid")
        run("config", "user.name", "test")
        (other / "pre.md").write_text("added on main later: %s\n" % self.OLD)
        run("add", "-A")
        run("commit", "-qm", "main adds the old form in a file the pull request never touches")
        run("push", "-q", "origin", "main")
        run("checkout", "-q", "-b", "fix2")
        (other / "a.md").write_text("fixed\n")
        run("commit", "-qam", "the pull request, cut after that")
        head = run("rev-parse", "HEAD")
        run("push", "-q", "origin", "HEAD:refs/pull/9/head")
        stale = self.git("rev-parse", "refs/remotes/origin/main").stdout.strip()
        self.assertNotEqual(stale, run("rev-parse", "main"))  # the driver is behind
        self.git("fetch", "-q", "origin", "refs/pull/9/head")  # but has the commit it is recording a fix for
        self.assertEqual(self.git("rev-parse", "refs/remotes/origin/main").stdout.strip(), stale)
        return head

    def test_a_stale_local_main_does_not_make_the_pull_request_own_what_main_added(self):
        head = self.main_moves_on_after_the_driver_last_fetched()
        for extra in ((), ("--head", head)):  # an artifact-only fix sweeps the pull request's head; a fix with a sha, that commit
            out = self.sweep_only(*extra, item="sweeprepo#9", FAKE_GH_HEAD=head)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("pre.md:1:", out.stderr)  # reported
            self.assertIn("reported, not refused", out.stderr)
            self.assertNotIn("is fixed, but its sweep still finds", out.stderr)

    def test_a_base_that_cannot_be_read_or_fetched_is_not_a_refusal(self):
        head = self.main_moves_on_after_the_driver_last_fetched()
        out = self.sweep_only("--head", head, item="sweeprepo#9", FAKE_GH_BASE="no-such-branch")  # gh names a branch origin does not have
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("cannot fetch the base branch no-such-branch", out.stderr)
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in self.run_records()], [("sweep-not-run", "base-unresolved", "base")])
        self.run_records_reset()
        out = self.sweep_only("--head", head, item="sweeprepo#9", FAKE_GH_FAIL="1")
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in self.run_records()], [("sweep-not-run", "base-unresolved", "base")])

    def test_a_match_the_pull_request_left_in_a_file_it_touches_still_refuses_with_the_base_fetched(self):
        head = self.main_moves_on_after_the_driver_last_fetched()
        out = self.sweep_only("--head", head, item="sweeprepo#9", FAKE_GH_HEAD=head)
        self.assertEqual(out.returncode, 0, out.stderr)
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [
            {"id": "old", "sweep": {"pattern": "fixed", "paths": ["*.md"]}}]}))  # a.md, which the pull request touched, holds `fixed`
        out = self.sweep_only("--head", head, item="sweeprepo#9", FAKE_GH_HEAD=head)
        self.assertEqual(out.returncode, 10, out.stderr)

    def test_the_break_glass_says_so_on_stderr_as_well_as_in_the_log(self):
        out = self.sweep_only(DISPOSITION_CHECK_SWEEP="off", FAKE_GH_FAIL="1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr.count("DISPOSITION_CHECK_SWEEP=off"), 1)

    def body(self, text):
        (self.item / "body.src.md").write_text(text)

    def test_a_description_that_still_says_the_old_form_refuses_a_fix_that_left_the_repo_clean(self):
        self.body("## What\n\nrun it as: tool --legacy-run tests/x\n")
        out = self.sweep_only()  # the pull request's own files are whole; other.md on main is only reported
        self.assertEqual(out.returncode, 10, out.stderr)
        self.assertIn("body.src.md:3:run it as: tool --legacy-run tests/x", out.stderr)
        self.assertIn("pr-open --edit", out.stderr)
        # the log keeps the description apart from the repo: a refusal over the description alone is not a repo hit
        record = self.run_records()[0]
        self.assertEqual((record["outcome"], record["hits"], record["description"], record["description_hits"]), ("sweep-refused", 0, "searched", 1))

    def test_the_log_says_whether_the_description_was_searched_missing_or_opted_out(self):
        self.body("## What\n\nrun it as: tool --new-run tests/x\n")
        self.assertEqual(self.sweep_only().returncode, 0)
        (self.item / "body.src.md").unlink()
        self.assertEqual(self.sweep_only().returncode, 0)  # no description saved: nothing to read, nothing refused
        self.body("a line that quotes the old form on purpose: tool --legacy-run tests/x\n")
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [
            {"id": "old", "sweep": {"pattern": "tool --legacy-run", "paths": ["*.md"], "description": False}}]}))
        self.assertEqual(self.sweep_only().returncode, 0)
        self.assertEqual([(r["outcome"], r["description"], r["description_hits"]) for r in self.run_records()],
                         [("sweep-pass", "searched", 0), ("sweep-pass", "missing", 0), ("sweep-pass", "opted-out", 0)])

    def test_a_description_that_is_clean_a_missing_one_and_an_opt_out_do_not_refuse(self):
        self.body("## What\n\nrun it as: tool --new-run tests/x\n")
        self.assertEqual(self.sweep_only().returncode, 0)
        (self.item / "body.src.md").unlink()
        self.assertEqual(self.sweep_only().returncode, 0)  # no description saved: nothing to read, nothing refused
        self.body("a line that quotes the old form on purpose: tool --legacy-run tests/x\n")
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [
            {"id": "old", "sweep": {"pattern": "tool --legacy-run", "paths": ["*.md"], "description": False}}]}))
        self.assertEqual(self.sweep_only().returncode, 0)

    def test_every_way_out_of_the_sweep_writes_one_log_line_that_names_its_cause(self):
        """The class behind two review findings: a change added a way for the sweep to refuse, pass or skip, and the log line did not say
        which. Each row is one way out, run through the real CLI; each must leave exactly one line, with the outcome, the `cause` and the
        per-source counts that tell the ways apart; a sweep that did not run also names its `step`. A row with `raw` writes that text as the saved
        return instead of a sweep. The rows are SWEEP_WAYS_OUT, which SweepEveryExit holds to the exits in the source."""
        rows = SWEEP_WAYS_OUT
        for name, the_sweep, description, env, code, expected in rows:
            with self.subTest(name):
                self.run_records_reset()
                path = self.item / "round-1" / "findings.json"
                if isinstance(the_sweep, str) and the_sweep.startswith("raw:"):
                    path.write_text(the_sweep[4:])
                else:
                    path.write_text(json.dumps({"findings": [{"id": "old", "sweep": the_sweep}]}))
                (self.item / "body.src.md").unlink(missing_ok=True)
                if description is not None:
                    self.body(description)
                env = dict(env)
                if env.pop("VIA", "") == "review-log":  # a review log whose fixed finding carries no head
                    log = self.item / "findings.jsonl"
                    log.write_text(disposition("r1.old", artifact="the docs") + "\n")
                    out = self.run_check("--repo", str(self.repo), str(log))
                else:
                    out = self.sweep_only(**env)
                self.assertEqual(out.returncode, code, out.stderr)
                records = self.run_records()
                self.assertEqual(len(records), 1, records)
                for field, value in expected.items():
                    self.assertEqual(records[0].get(field), value, (field, records[0]))
                if records[0]["outcome"] == "sweep-not-run":
                    self.assertTrue(records[0]["reason"], records[0])  # the old field stays beside the cause
        self.run_records_reset()  # a finding with no sweep has nothing to run: no line, by design
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [{"id": "old"}]}))
        self.assertEqual(self.sweep_only().returncode, 0)
        self.assertEqual(self.run_records(), [])

    def test_a_crash_or_an_interrupt_anywhere_in_the_sweep_is_one_not_run_line(self):
        """The guard wraps the whole decision, not only the search. A crash is a not-run line and never an exit 1; an interrupt or an exit logs
        its line and goes on being raised. Run in-process, with each step of the decision made to fail in turn."""
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("disposition_check_under_test", str(SCRIPT))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [{"id": "old", "sweep": {"pattern": "x", "paths": ["*.md"]}}]}))
        self.git("fetch", "-q", "origin", "refs/pull/7/head")  # the head is in the checkout, so the search itself can run
        resolve = lambda run: (self.pr_head, None, "")
        steps = [("sweep_of", ""), ("run_sweep", self.pr_head), ("run_description_sweep", self.pr_head), ("git", self.pr_head)]  # step, the head known by then
        for step, head in steps:
            for cause, make, raised in GUARD_WAYS_OUT:
                with self.subTest("%s raises %s" % (step, cause)):
                    self.run_records_reset()
                    real = getattr(mod, step)
                    def fail(*a, **k):
                        raise make()
                    setattr(mod, step, fail)
                    mod.LOG["path"] = self.runlog
                    try:
                        if raised:
                            with self.assertRaises(raised):
                                mod.check_sweep(str(self.repo), str(self.item), "r1.old", "here", resolve, lambda h: (self.pr_head, ""))
                        else:
                            self.assertEqual(mod.check_sweep(str(self.repo), str(self.item), "r1.old", "here", resolve, lambda h: (self.pr_head, "")), mod.NOT_RUN)
                    finally:
                        setattr(mod, step, real)
                    records = self.run_records()
                    self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in records], [("sweep-not-run", cause, "guard")], records)
                    self.assertEqual(records[0]["head"], head, "the line names the head once it is known, and only then")

    def test_a_review_log_run_without_a_head_says_so_for_a_finding_that_has_a_sweep(self):
        log = self.item / "findings.jsonl"
        log.write_text(disposition("r1.old", artifact="the docs") + "\n")
        out = self.run_check("--repo", str(self.repo), str(log))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([(r["outcome"], r["cause"]) for r in self.run_records()], [("sweep-not-run", "no-head")])
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [{"id": "old"}]}))
        self.run_records_reset()
        self.assertEqual(self.run_check("--repo", str(self.repo), str(log)).returncode, 0)
        self.assertEqual(self.run_records(), [])  # no sweep, no line

    def test_what_cannot_be_resolved_exits_2_and_is_logged_as_not_run_with_the_reason(self):
        out = self.sweep_only(FAKE_GH_FAIL="1")
        self.assertEqual(out.returncode, 2)
        self.assertIn("could not run", out.stderr)
        out = self.sweep_only(item="otherrepo#7")
        self.assertEqual(out.returncode, 2)
        records = self.run_records()
        self.assertEqual([(r["outcome"], r["cause"], r["step"]) for r in records], [("sweep-not-run", "head-unresolved", "head")] * 2)
        self.assertIn("no such pull request", records[0]["reason"])
        self.assertIn("is not the repo otherrepo", records[1]["reason"])

    def test_a_finding_with_no_sweep_never_asks_github(self):
        (self.item / "round-1" / "findings.json").write_text(json.dumps({"findings": [{"id": "old"}]}))
        self.assertEqual(self.sweep_only(FAKE_GH_FAIL="1").returncode, 0)
        self.assertEqual(self.run_records(), [])

    def test_a_round_of_several_readers_keeps_each_readers_sweep_in_its_own_folder(self):
        (self.item / "round-1" / "findings.json").unlink()
        reader = self.item / "round-1" / "simplicity"
        reader.mkdir()
        (reader / "findings.json").write_text(json.dumps({"findings": [{"id": "old", "sweep": {"pattern": "fixed", "paths": ["*.md"]}}]}))
        self.assertEqual(self.sweep_only().returncode, 10)


class SweepStructure(unittest.TestCase):
    """The shape that keeps "one log line per sweep, naming its cause" true as the sweep grows. The table test covers the ways out there are;
    these read the source, so a way out added later cannot skip the line, and the cause cannot be typed at a return or hidden by merging
    sources. Each fails on the first version that had a bare return or a hand-set outcome in the judging code."""

    @classmethod
    def setUpClass(cls):
        import ast
        cls.ast = ast
        cls.tree = ast.parse(SCRIPT.read_text())
        cls.funcs = {n.name: n for n in ast.walk(cls.tree) if isinstance(n, ast.FunctionDef)}

    def calls(self, node):
        return [c for c in self.ast.walk(node) if isinstance(c, self.ast.Call)]

    @staticmethod
    def name_of(call):
        f = call.func
        return f.id if hasattr(f, "id") else getattr(f, "attr", "")

    JUDGING = ("sweep_verdict", "search", "conclude", "head_of", "run_sweep", "run_description_sweep")  # the code that decides; check_sweep reports

    def test_the_judging_code_only_returns_a_verdict_or_raises_not_run_and_never_logs_prints_or_exits(self):
        returns = {"sweep_verdict": ("verdict", "no_spec", "conclude"), "conclude": ("verdict",), "search": ("SearchResult",)}
        for name in self.JUDGING:
            for node in self.ast.walk(self.funcs[name]):
                if isinstance(node, self.ast.Return) and name in returns and not (isinstance(node.value, self.ast.Call) and self.name_of(node.value) in returns[name]):
                    self.fail("line %d: a way out of %s must be %s" % (node.lineno, name, " or ".join(returns[name])))
                if isinstance(node, self.ast.Raise) and not (isinstance(node.exc, self.ast.Call) and self.name_of(node.exc) == "NotRun"):
                    self.fail("line %d: the only raise in %s is `raise NotRun(run, cause, step, reason)`; anything else skips the cause" % (node.lineno, name))
            for call in self.calls(self.funcs[name]):
                if self.name_of(call) in {"write_log", "print", "exit", "_exit"}:
                    self.fail("line %d: %s decides; check_sweep writes the line and prints" % (call.lineno, name))
                if self.name_of(call) == "git":
                    self.fail("line %d: %s runs git through sweep_git(run, cause, step, ...), which raises the step's not-run on a failed call" % (call.lineno, name))

    def test_no_spec_is_the_one_exit_without_a_line_and_has_one_return_site(self):
        sites = [n for n in self.ast.walk(self.funcs["sweep_verdict"]) if isinstance(n, self.ast.Return) and self.name_of(n.value) == "no_spec"]
        self.assertEqual(len(sites), 1, "a finding with no sweep is returned from exactly one place")
        for call in self.calls(self.tree):  # no other code builds a verdict with no outcome
            if self.name_of(call) in ("verdict", "Verdict"):
                outcome = call.args[1] if len(call.args) > 1 else None
                if isinstance(outcome, self.ast.Constant) and outcome.value is None and self.name_of(call) != "Verdict":
                    self.fail("line %d: only no_spec() makes a verdict with no log line" % call.lineno)
        no_spec_body = self.calls(self.funcs["no_spec"])
        self.assertEqual([self.name_of(c) for c in no_spec_body], ["Verdict"])
        self.assertEqual(sum(1 for c in self.calls(self.tree) if self.name_of(c) == "Verdict"), 2)  # verdict() and no_spec() are the only makers

    def test_sources_are_never_added_together_inside_the_judging_code(self):
        for name in ("search", "conclude"):
            for node in self.ast.walk(self.funcs[name]):
                if isinstance(node, self.ast.BinOp) and isinstance(node.op, self.ast.Add):
                    self.fail("line %d: a `+` in %s can merge hits from two sources; keep them in `found`, one entry per source" % (node.lineno, name))

    def test_the_cause_is_derived_from_the_counts_and_never_set_at_a_pass_or_a_refusal(self):
        for call in self.calls(self.funcs["conclude"]):
            if self.name_of(call) == "verdict" and len(call.args) > 1 and isinstance(call.args[1], self.ast.Constant) and call.args[1].value in ("sweep-pass", "sweep-refused"):
                if "cause" in [k.arg for k in call.keywords]:
                    self.fail("line %d: Verdict.record() derives the cause of a pass or a refusal" % call.lineno)

    def test_one_write_site_and_the_guard_covers_the_whole_decision(self):
        guard = self.funcs["check_sweep"]
        writes = [c for c in self.calls(guard) if self.name_of(c) == "write_log"]
        self.assertEqual(len(writes), 1)
        tries = [n for n in self.ast.walk(guard) if isinstance(n, self.ast.Try)]
        self.assertEqual(len(tries), 1)
        self.assertEqual([self.name_of(c) for c in self.calls(ast_body(self.ast, tries[0].body))].count("sweep_verdict"), 1)
        self.assertEqual([h.type.id for h in tries[0].handlers], ["NotRun", "Exception", "BaseException"])  # in this order: NotRun is an Exception
        # every sweep log line comes from check_sweep: no other function writes a sweep outcome
        for name, fn in self.funcs.items():
            if name == "check_sweep":
                continue
            for call in self.calls(fn):
                if self.name_of(call) == "write_log":
                    outcomes = [k.value.value for k in call.keywords if k.arg == "outcome" and isinstance(k.value, self.ast.Constant)]
                    self.assertFalse([o for o in outcomes if str(o).startswith("sweep-")], "%s writes a sweep line; only check_sweep may" % name)

    def test_main_calls_the_sweep_with_no_condition_around_it(self):
        main = self.funcs["main"]
        parents = {}
        for node in self.ast.walk(main):
            for child in self.ast.iter_child_nodes(node):
                parents[child] = node
        sites = [c for c in self.calls(main) if self.name_of(c) == "check_sweep"]
        self.assertEqual(len(sites), 2)  # --sweep-only, and each fixed finding of a review log
        for site in sites:
            node = site
            while node in parents:
                node = parents[node]
                in_test = any(site is n for n in self.ast.walk(node.test)) if isinstance(node, self.ast.If) else False
                if isinstance(node, self.ast.If) and not in_test and not (isinstance(node.test, self.ast.Name) and node.test.id == "sweep_only"):
                    self.fail("line %d: check_sweep sits under a condition; what has no sweep, no head or no item is decided inside it" % site.lineno)


class SweepEveryExit(unittest.TestCase):
    """The class behind four review rounds: a way out of the sweep that no test kills. Rows were added for the exits that were named, and the
    next shape of exit slipped past. This holds the structure instead, read from the AST, so the shape of an exit cannot hide:
      - a not-run exit is `raise NotRun(run, cause, step, reason)` or `sweep_git(run, cause, step, ...)` (which raises it), or the guard's
        `not_run(...)`; each gives a (cause, step) of literals no other exit gives, and each pair has a row that asserts it;
      - a not-run verdict is built in one place (not_run), a pass or a refusal in one place each (conclude), the skip in one place;
      - conclude takes a SearchResult, and only search() makes one, after the grep and the diff have returned: an early pass cannot exist;
      - a cause or step the reader cannot resolve to literals is red, never read as something else."""

    EXIT_CALLS = {"NotRun": (1, 2), "sweep_git": (1, 2), "not_run": (3, 4)}  # name: where its cause and its step sit among the arguments
    PLUMBING = ("not_run", "NotRun", "sweep_git")  # the bodies that forward a cause and a step they are given; pinned by test_the_plumbing_is_pinned

    @classmethod
    def setUpClass(cls):
        import ast
        cls.ast = ast
        cls.tree = ast.parse(SCRIPT.read_text())
        cls.funcs = {n.name: n for n in ast.walk(cls.tree) if isinstance(n, ast.FunctionDef)}

    def inside(self, call):
        """The module-level function or class that holds this call (a method counts as its class, a nested function as its outer one)."""
        holders = [d for d in self.tree.body if isinstance(d, (self.ast.FunctionDef, self.ast.ClassDef)) and d.lineno <= call.lineno <= d.end_lineno]
        return holders[0].name if holders else ""

    def calls_named(self, *names):
        a = self.ast
        return [c for c in a.walk(self.tree) if isinstance(c, a.Call) and ((isinstance(c.func, a.Name) and c.func.id in names) or (isinstance(c.func, a.Attribute) and c.func.attr in names))]

    def literals(self, node, what, line):
        """The strings an argument can be: a literal, or either arm of `a if c else b`. Anything else (a variable, a subscript, a call) is red."""
        a = self.ast
        if isinstance(node, a.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, a.IfExp):
            return self.literals(node.body, what, line) + self.literals(node.orelse, what, line)
        self.fail("line %d: the %s of an exit must be a string literal or an `if` of literals, and this is %s; the test cannot tell which exit it is"
                  % (line, what, a.dump(node)[:60]))

    def not_run_pairs(self):
        """[(cause, step, line)] for every not-run exit in the script, outside the plumbing that forwards them."""
        pairs = []
        for call in self.calls_named(*self.EXIT_CALLS):
            name = call.func.id if isinstance(call.func, self.ast.Name) else call.func.attr
            if self.inside(call) in self.PLUMBING:
                continue
            ci, si = self.EXIT_CALLS[name]
            self.assertGreater(len(call.args), si, "line %d: %s(...) without its cause and step" % (call.lineno, name))
            for cause in self.literals(call.args[ci], "cause", call.lineno):
                for step in self.literals(call.args[si], "step", call.lineno):
                    pairs.append((cause, step, call.lineno))
        return pairs

    def verdict_sites(self):
        """[(code, outcome, function)] for every verdict(...) the script makes."""
        sites = []
        for call in self.calls_named("verdict"):
            code = call.args[0].id if call.args and isinstance(call.args[0], self.ast.Name) else None
            outcome = call.args[1].value if len(call.args) > 1 and isinstance(call.args[1], self.ast.Constant) else None
            self.assertTrue(code and outcome, "line %d: verdict(...) takes a code name and an outcome literal" % call.lineno)
            sites.append((code, outcome, self.inside(call)))
        return sites

    def exits_in_the_source(self):
        """The set of (outcome, cause, step) of every exit the script can make."""
        a = self.ast
        found = {("sweep-not-run", c, st) for c, st, _ in self.not_run_pairs()}
        for call in self.calls_named("verdict"):
            if call.args[1].value == "sweep-skipped":
                found |= {("sweep-skipped", c, None) for kw in call.keywords if kw.arg == "cause" for c in self.literals(kw.value, "cause", call.lineno)}
        # a pass or a refusal gets its cause from Verdict.record(): a refusal names the sources that matched (each alone, and all together),
        # and a pass is `outside-only` or `clean`
        sources = list(dict.fromkeys(t.slice.value for t in a.walk(self.funcs["search"]) if isinstance(t, a.Subscript) and isinstance(t.value, a.Name)
                                     and t.value.id == "found" and isinstance(t.slice, a.Constant) and isinstance(t.ctx, a.Store)))  # `found["files"]` is set twice
        self.assertTrue(sources, "no `found[...] =` in search: where do the matches go?")
        found |= {("sweep-refused", c, None) for c in set(sources) | {"+".join(sources)}}
        found |= {("sweep-pass", arm.value, None) for n in a.walk(self.funcs["record"]) if isinstance(n, a.IfExp)
                  for arm in (n.body, n.orelse) if isinstance(arm, a.Constant) and isinstance(arm.value, str)}
        return found

    def asserted_by_the_rows(self):
        rows = {(r[5].get("outcome"), r[5].get("cause"), r[5].get("step")) for r in SWEEP_WAYS_OUT}
        return rows | {("sweep-not-run", cause, "guard") for cause, _, _ in GUARD_WAYS_OUT}

    def test_every_not_run_exit_has_a_cause_and_step_pair_of_its_own(self):
        pairs = self.not_run_pairs()
        self.assertGreaterEqual(len(pairs), 10)  # spec x2, head x2, files-search, description-search, base, diff, crash, interrupted
        seen = {}
        for cause, step, line in pairs:
            self.assertNotIn((cause, step), seen, "line %d: a second exit with (%s, %s), as at line %d: one row cannot tell them apart, so a deleted one passes" % (line, cause, step, seen.get((cause, step), 0)))
            seen[(cause, step)] = line

    def test_a_pass_a_refusal_a_skip_and_a_not_run_are_each_built_in_one_place(self):
        self.assertEqual(sorted(self.verdict_sites()), sorted([("NOT_RUN", "sweep-not-run", "not_run"), ("PASS", "sweep-skipped", "sweep_verdict"),
                                                               ("PASS", "sweep-pass", "conclude"), ("REFUSED", "sweep-refused", "conclude")]),
                         "a verdict made anywhere else is a way out the rows may not know")

    def test_a_pass_or_a_refusal_is_built_only_from_a_search_result_that_search_returns_after_the_grep_and_the_diff(self):
        a = self.ast
        self.assertEqual([p.arg for p in self.funcs["conclude"].args.args][0], "result")
        made = self.calls_named("SearchResult")
        self.assertEqual([self.inside(c) for c in made], ["search"], "a SearchResult is made in search() alone")
        last_step = max(c.lineno for c in self.calls_named("run_sweep", "run_description_sweep", "sweep_git") if self.inside(c) == "search")
        self.assertGreater(made[0].lineno, last_step, "the SearchResult is made after the file search, the description search and the diff")
        users = [c for c in self.calls_named("conclude")]
        self.assertEqual([self.inside(c) for c in users], ["sweep_verdict"])
        self.assertTrue(isinstance(users[0].args[0], a.Call) and users[0].args[0].func.id == "search", "conclude() is handed search()'s result, nothing else")

    def test_the_plumbing_is_pinned(self):
        """The three bodies that forward a cause and a step they are given are the only places allowed to do it."""
        self.assertEqual([self.inside(c) for c in self.calls_named("not_run") if self.inside(c) in self.PLUMBING], ["NotRun"])
        self.assertEqual([self.inside(c) for c in self.calls_named("NotRun") if self.inside(c) in self.PLUMBING], ["sweep_git"])
        self.assertEqual(len([c for c in self.calls_named("not_run") if self.inside(c) == "not_run"]), 0)
        self.assertEqual(len(self.calls_named("Verdict")), 2)  # verdict() and no_spec() make every Verdict

    def test_every_exit_in_the_source_has_a_row_that_asserts_its_outcome_cause_and_step(self):
        missing = sorted(self.exits_in_the_source() - self.asserted_by_the_rows(), key=str)
        self.assertEqual(missing, [], "these exits of the sweep have no row in SWEEP_WAYS_OUT asserting them: add one")

    def test_every_row_names_an_exit_that_is_still_in_the_source(self):
        exits = self.exits_in_the_source()
        stale = sorted((t for t in self.asserted_by_the_rows() if t[1] is not None and t not in exits), key=str)
        self.assertEqual(stale, [], "these rows assert an exit the script no longer has")

    def test_help_names_every_line_field_cause_and_step_the_log_can_hold(self):
        """--help is where a person learns what a sweep line holds, so a field, a cause or a step added to the code and not to --help fails here."""
        a = self.ast
        fields = {"outcome", "item", "finding"}  # what check_sweep hands write_log
        fields |= {kw.arg for c in self.calls_named("verdict", "not_run") for kw in c.keywords if kw.arg}
        fields |= {t.slice.value for t in a.walk(self.funcs["record"]) if isinstance(t, a.Subscript) and isinstance(t.ctx, a.Store) and isinstance(t.slice, a.Constant)}
        lists = {}
        for n in self.tree.body:
            if isinstance(n, a.Assign) and getattr(n.targets[0], "id", "") in ("NOT_RUN_STEPS", "NOT_RUN_CAUSES"):
                lists[n.targets[0].id] = a.literal_eval(n.value)
        helped = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30).stdout
        log_part = " ".join(helped[helped.index("A sweep adds exactly one line"):].split())
        for field in sorted(fields):
            self.assertRegex(log_part, r"\b%s\b" % field, "the field `%s` of a sweep line is not in --help" % field)
        for name in ("NOT_RUN_CAUSES", "NOT_RUN_STEPS"):
            self.assertIn(", ".join(lists[name]), log_part, "--help must list %s, in order" % name)
        self.assertIn("env-off", log_part)

    def test_every_not_run_pair_is_in_the_closed_lists(self):
        namespace = {}
        for n in self.tree.body:
            if isinstance(n, self.ast.Assign) and getattr(n.targets[0], "id", "") in ("NOT_RUN_STEPS", "NOT_RUN_CAUSES"):
                namespace[n.targets[0].id] = self.ast.literal_eval(n.value)
        pairs = self.not_run_pairs()
        for cause, step, line in pairs:
            self.assertIn(cause, namespace["NOT_RUN_CAUSES"], "line %d" % line)
            self.assertIn(step, namespace["NOT_RUN_STEPS"], "line %d" % line)
        self.assertEqual({c for c, _, _ in pairs}, set(namespace["NOT_RUN_CAUSES"]), "a cause in NOT_RUN_CAUSES that no exit uses, or the reverse")
        self.assertEqual({st for _, st, _ in pairs}, set(namespace["NOT_RUN_STEPS"]), "a step in NOT_RUN_STEPS that no exit uses, or the reverse")


def ast_body(ast_module, body):
    return ast_module.Module(body=body, type_ignores=[])


if __name__ == "__main__":
    unittest.main()
