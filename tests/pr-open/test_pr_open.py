"""Black-box test for dot_local/bin/executable_pr-open.tmpl: the one command that checks a PR description and opens (or edits) the PR.

Nothing reaches GitHub. The repo is a scratch git repository with a bare local `origin`. `gh`, `pr-body-check` and `pr-record` are stand-ins on PATH that
write their arguments to a log; the fake check refuses a body that holds the word REFUSEME and says so on stdout, as the real one does.

    python3 -m unittest discover -s tests/pr-open -v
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
import bin_render  # noqa: E402
import gitcopy  # noqa: E402
import old_suite  # noqa: E402
import public_text_table  # noqa: E402
SCRIPT, WORK_SCRIPT = (bin_render.script("pr-open", profile) for profile in (bin_render.PERSONAL, bin_render.WORK))
LIMITS_CHECK = bin_render.script("known-limits-check", bin_render.WORK, bin_render.HARNESS_BIN)  # the real check, not a stand-in

FAKE_GH = r'''#!/bin/sh
printf 'gh' >> "$FAKE_LOG"; for a in "$@"; do printf ' [%s]' "$a" >> "$FAKE_LOG"; done; printf '\n' >> "$FAKE_LOG"
case "$1 $2" in
  "pr create") for a in "$@"; do [ "$prev" = --body-file ] && cp "$a" "$FAKE_POSTED"; prev=$a; done
               [ -z "${FAKE_GH_FAIL-}" ] || { echo "boom" >&2; exit 1; }
               echo "https://github.com/cartwmic/scratch/pull/42" ;;
  "api -X") for a in "$@"; do case $a in body=@*) cp "${a#body=@}" "$FAKE_POSTED" ;; esac; done
            echo "https://github.com/cartwmic/scratch/pull/7" ;;
  "api repos/"*) echo "${FAKE_PR_INFO:-open false}" ;;
esac
'''

FAKE_PUBLIC_TEXT_CHECK = r'''#!/bin/sh
# Stands in for public-text-check: records its arguments in $FAKE_PTC_LOG (none by default), exits as FAKE_PTC_EXIT says, and refuses a title or a body file that holds PRIVATEME.
log=${FAKE_PTC_LOG:-/dev/null}
printf 'public-text-check' >> "$log"; for a in "$@"; do printf ' [%s]' "$a" >> "$log"; done; printf '\n' >> "$log"
[ -z "${FAKE_PTC_EXIT-}" ] || { echo "fake public-text-check said: no" >&2; exit "$FAKE_PTC_EXIT"; }
prev=
for a in "$@"; do
  case $prev in
    --file) f=${a#*=}; if grep -q PRIVATEME "$f"; then echo "  body:1: owner name" >&2; exit 1; fi ;;
    --title) case $a in *PRIVATEME*) echo "  title:1: owner name" >&2; exit 1 ;; esac ;;
  esac
  prev=$a
done
exit 0
'''

FAKE_CHECK = r'''#!/bin/sh
printf 'pr-body-check' >> "$FAKE_LOG"; for a in "$@"; do printf ' [%s]' "$a" >> "$FAKE_LOG"; done; printf '\n' >> "$FAKE_LOG"
# the claims form: --claims-out OUT gets the body with each claim token expanded (here, to the word EXPANDED), and only when the check passes
out=; prev=; for a in "$@"; do [ "$prev" = --claims-out ] && out=$a; prev=$a; done
while [ $# -gt 0 ]; do [ "$1" = --body-file ] && body=$2; shift; done
if grep -q REFUSEME "$body"; then echo "pr-body-check: FAIL $body (bookkeeping in the description)"; exit 1; fi
[ -z "$out" ] || sed 's/{{claim:[0-9a-f]*}}/EXPANDED/g' "$body" > "$out"
echo "pr-body-check: OK $body"
'''

FAKE_RECORD = r'''#!/bin/sh
[ "$1" != src-path ] || { echo "${FAKE_SRC_DIR:-/srcs}/$2.src.md"; exit 0; }
echo "${FAKE_RECORD_DIR:-/records}/$2.md"
'''


LABELLED = "What changed.\n\nLimits: the font has no emoji.\n\nProven: ran it.\n"  # the past mistake: a limit outside "## Known limits"
PERMANENT = "What changed.\n\n## Known limits\n- The font has no emoji, accepted as permanent.\n\n## Proven\nran it.\n"


class Base(unittest.TestCase):
    SCRIPT = SCRIPT
    _seed_tmp = None
    _seed_origin = None
    _seed_repo = None

    @classmethod
    def setUpClass(cls):
        if not old_suite.OLD:
            cls._seed_tmp = Path(tempfile.mkdtemp(prefix="pr-open-seed-"))
            cls.addClassCleanup(shutil.rmtree, cls._seed_tmp, True)
            cls._seed_origin = cls._seed_tmp / "origin.git"
            cls._seed_repo = cls._seed_tmp / "work"
            git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
            def g(cwd, *args):
                subprocess.run(["git", *args], cwd=cwd, env=git_env, check=True, capture_output=True, text=True)
            g(cls._seed_tmp, "init", "-q", "--bare", "-b", "main", str(cls._seed_origin))
            g(cls._seed_tmp, "clone", "-q", str(cls._seed_origin), str(cls._seed_repo))
            (cls._seed_repo / "a.txt").write_text("one\n")
            g(cls._seed_repo, "add", "a.txt")
            g(cls._seed_repo, "commit", "-q", "-m", "first")
            g(cls._seed_repo, "push", "-q", "origin", "main")
            g(cls._seed_repo, "remote", "set-head", "origin", "main")
            g(cls._seed_repo, "remote", "set-url", "origin", "https://github.com/cartwmic/scratch.git")
            g(cls._seed_repo, "config", "remote.origin.pushurl", str(cls._seed_origin))
            g(cls._seed_repo, "checkout", "-q", "-b", "feature")
            (cls._seed_repo / "a.txt").write_text("two\n")
            g(cls._seed_repo, "commit", "-q", "-am", "second")

    @classmethod
    def tearDownClass(cls):
        if cls._seed_tmp is not None:
            shutil.rmtree(cls._seed_tmp, ignore_errors=True)
            cls._seed_tmp = cls._seed_origin = cls._seed_repo = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pr-open-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for name, text in (("gh", FAKE_GH), ("pr-body-check", FAKE_CHECK), ("pr-record", FAKE_RECORD), ("public-text-check", FAKE_PUBLIC_TEXT_CHECK)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        self.log = self.dir / "calls.log"
        self.posted = self.dir / "posted.md"
        self.origin = self.dir / "origin.git"
        self.repo = self.dir / "work"
        if self._seed_origin is not None:
            gitcopy.copytree(self._seed_origin, self.origin)
            gitcopy.copytree(self._seed_repo, self.repo)
            cfg = self.repo / ".git/config"
            cfg.write_text(cfg.read_text().replace(str(self._seed_origin), str(self.origin)))
        else:
            self.git(self.dir, "init", "-q", "--bare", "-b", "main", str(self.origin))
            self.git(self.dir, "clone", "-q", str(self.origin), str(self.repo))
            (self.repo / "a.txt").write_text("one\n")
            self.git(self.repo, "add", "a.txt")
            self.git(self.repo, "commit", "-q", "-m", "first")
            self.git(self.repo, "push", "-q", "origin", "main")
            self.git(self.repo, "remote", "set-head", "origin", "main")
            self.git(self.repo, "remote", "set-url", "origin", "https://github.com/cartwmic/scratch.git")
            self.git(self.repo, "config", "remote.origin.pushurl", str(self.origin))  # `get-url` says GitHub, a push goes to the bare repo
            self.git(self.repo, "checkout", "-q", "-b", "feature")
            (self.repo / "a.txt").write_text("two\n")
            self.git(self.repo, "commit", "-q", "-am", "second")
        self.body = self.dir / "body.md"
        self.body.write_text("What changed and why.\n\nProven: ran it.\n")

    def git(self, cwd, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout

    def run_open(self, *args, stdin=None, extra_env=None):
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.dir), "FAKE_LOG": str(self.log), "FAKE_POSTED": str(self.posted),
               **({"KNOWN_LIMITS_CHECK": str(LIMITS_CHECK)} if self.SCRIPT is WORK_SCRIPT else {})}  # on the personal profile there is none
        env.setdefault("FAKE_SRC_DIR", str(self.dir / "srcs"))
        env.update(extra_env or {})
        return subprocess.run(["sh", str(self.SCRIPT), *args], cwd=self.repo, env=env, input=stdin, capture_output=True, text=True, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def patches(self):
        return [c for c in self.calls() if "[PATCH]" in c]

    def remote_branches(self):
        return self.git(self.origin, "branch", "--list").split()


class PrOpen(Base):
    def test_create_from_another_repos_checkout_is_refused_before_anything_is_checked_or_pushed(self):
        """homelab#676: pr-open ran from the coordinator checkout with --repo for homelab pushed the branch to the coordinator."""
        result = self.run_open("--title", "T", "--body-file", str(self.body), "--repo", "cartwmic/other")
        self.assertEqual(result.returncode, 2)
        last = result.stderr.strip().splitlines()[-1]
        self.assertTrue(last.startswith("[pr-open] ERROR: this directory's origin is cartwmic/scratch, not cartwmic/other"), last)
        self.assertNotIn("feature", self.remote_branches())
        self.assertEqual(self.calls(), [])  # no check, no gh call: nothing else ran either
        self.assertFalse(self.git(self.origin, "log", "--all", "--oneline").count("second"))

    def test_create_with_the_repo_of_this_origin_still_works_in_any_case_and_url_form(self):
        self.git(self.repo, "remote", "set-url", "origin", "git@github.com:Cartwmic/Scratch.git")
        result = self.run_open("--title", "T", "--body-file", str(self.body), "--repo", "cartwmic/scratch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("feature", self.remote_branches())

    def test_a_refused_body_creates_and_pushes_nothing(self):
        self.body.write_text("REFUSEME\n")
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertIn("pr-body-check: FAIL", result.stdout)  # the check's own message is shown
        self.assertEqual(result.stderr.strip().splitlines()[-1].split(":")[0], "[pr-open] ERROR")
        self.assertIn("nothing was created", result.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("gh")])
        self.assertNotIn("feature", self.remote_branches())

    # -- public-text-check: the text is read for private details before anything is pushed, created or changed -----------------------------

    def ptc_calls(self):
        log = self.dir / "ptc.log"
        return log.read_text().splitlines() if log.exists() else []

    def test_create_reads_the_title_the_body_and_the_branch_commits_before_pushing(self):
        result = self.run_open("--title", "A title", "--body-file", str(self.body), extra_env={"FAKE_PTC_LOG": str(self.dir / "ptc.log")})
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.ptc_calls()
        self.assertRegex(call, r"^public-text-check \[--repo\] \[cartwmic/scratch\] \[--caller\] \[pr-open\] \[--title\] \[A title\] \[--file\] \[body=[^\]]*pr-open-body[^\]]*\] \[--commits\] \[origin/main\.\.HEAD\]$")

    def test_create_with_private_text_in_the_title_or_the_description_pushes_and_creates_nothing(self):
        for title, text in (("PRIVATEME title", "clean\n"), ("T", "PRIVATEME in the body\n")):
            with self.subTest(title=title):
                self.body.write_text(text)
                result = self.run_open("--title", title, "--body-file", str(self.body))
                self.assertEqual(result.returncode, 1)
                self.assertIn("carries private details", result.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("gh")])
                self.assertNotIn("feature", self.remote_branches())

    def test_a_made_up_key_in_a_commit_message_is_refused_by_the_real_check_and_nothing_is_pushed_or_created(self):
        shutil.copy(ROOT / "dot_local/bin/executable_public-text-check", self.bin / "public-text-check")
        (self.bin / "public-text-check").chmod(0o755)
        table = self.dir / "classes.json"
        table.write_text(public_text_table.render())
        terms = self.dir / "terms"  # the list of private words the session names (PUBLIC_TEXT_TERMS_FILE) reaches the check
        terms.write_text("zebra-host\n")
        env = {"PUBLIC_TEXT_CLASSES_FILE": str(table), "PUBLIC_TEXT_TERMS_FILE": str(terms)}
        result = self.run_open("--title", "It ran on zebra-host", "--body-file", str(self.body), extra_env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("title:1: private term", result.stderr)
        key = "ghp_" + "aB3" * 12
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "third\n\nthe token is " + key)
        result = self.run_open("--title", "T", "--body-file", str(self.body), extra_env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertRegex(result.stderr, r"commit [0-9a-f]{8}:3: key or token")
        self.assertNotIn(key, result.stdout + result.stderr)
        self.assertFalse([c for c in self.calls() if "[create]" in c])
        self.assertNotIn("feature", self.remote_branches())
        self.git(self.repo, "commit", "-q", "--amend", "--allow-empty", "-m", "third")
        result = self.run_open("--title", "T", "--body-file", str(self.body), extra_env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("feature", self.remote_branches())

    def test_edit_reads_the_posted_body_and_a_given_title_and_refuses_before_the_patch(self):
        result = self.run_open("--edit", "7", "--body-file", str(self.body), "--title", "New", extra_env={"FAKE_PTC_LOG": str(self.dir / "ptc.log")})
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.ptc_calls()
        self.assertRegex(call, r"^public-text-check \[--repo\] \[cartwmic/scratch\] \[--caller\] \[pr-open\] \[--title\] \[New\] \[--file\] \[body=[^\]]*\]$")
        self.body.write_text("PRIVATEME\n")
        result = self.run_open("--edit", "7", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.patches()[1:], [])  # only the first edit patched

    def test_a_public_text_check_that_cannot_run_or_is_missing_stops_create_and_edit(self):
        for args in (("--title", "T", "--body-file", str(self.body)), ("--edit", "7", "--body-file", str(self.body))):
            result = self.run_open(*args, extra_env={"FAKE_PTC_EXIT": "2"})
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("public-text-check could not run", result.stderr)
        (self.bin / "public-text-check").unlink()
        result = self.run_open("--title", "T", "--body-file", str(self.body), extra_env={"PATH": "%s:/usr/bin:/bin" % self.bin})
        self.assertEqual(result.returncode, 2)
        self.assertIn("public-text-check is not on PATH", result.stderr)
        self.assertNotIn("feature", self.remote_branches())
        self.assertFalse(self.patches())

    def test_an_accepted_body_pushes_the_branch_and_opens_the_pr(self):
        result = self.run_open("--title", "A title", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertTrue(lines[0].startswith("pr-body-check: OK"))  # the body check's own pass line
        self.assertEqual(lines[1], "https://github.com/cartwmic/scratch/pull/42")
        self.assertIn("/records/cartwmic/scratch#42.md", lines[2])  # where the agent record goes
        self.assertIn("pr-body-check cartwmic/scratch 42 --skip-intent-review", lines[3])  # the form that reads the record; the --body-file form does not
        self.assertIn("feature", self.remote_branches())
        calls = self.calls()
        self.assertTrue(calls[0].startswith("pr-body-check [--repo] [cartwmic/scratch] [--body-file] ["), calls)  # the repository is always passed: with none the check treats the target as public
        self.assertIn("[--base] [origin/main]", calls[0])  # the same branch commits and diff as the hook's own form reads
        create = calls[1]
        for part in ("[pr] [create]", "[--repo] [cartwmic/scratch]", "[--base] [main]", "[--head] [feature]", "[--title] [A title]", "[--body-file]"):
            self.assertIn(part, create)
        self.assertNotIn("--draft", create)
        self.assertEqual(self.posted.read_text(), self.body.read_text())

    def test_the_check_reads_a_private_copy_and_the_post_is_that_copy(self):
        self.run_open("--title", "T", "--body-file", str(self.body))
        calls = self.calls()
        checked = calls[0].split("[--body-file] [")[1].split("]")[0]
        posted = calls[1].split("[--body-file] [")[1].split("]")[0]
        self.assertEqual(checked, posted)
        self.assertNotEqual(checked, str(self.body))
        self.assertFalse(Path(checked).exists())  # removed when the command ends

    def test_draft_is_passed_through(self):
        self.assertEqual(self.run_open("--title", "T", "--body-file", str(self.body), "--draft").returncode, 0)
        self.assertIn("[--draft]", self.calls()[1])

    def test_the_body_can_come_from_stdin(self):
        result = self.run_open("--title", "T", "--body-file", "-", stdin="from stdin\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.posted.read_text(), "from stdin\n")

    def test_a_branch_that_already_has_an_upstream_is_pushed_only_when_ahead(self):
        self.git(self.repo, "push", "-q", "-u", "origin", "feature")
        self.run_open("--title", "T", "--body-file", str(self.body))
        sha = self.git(self.origin, "rev-parse", "feature").strip()
        self.assertEqual(sha, self.git(self.repo, "rev-parse", "HEAD").strip())
        (self.repo / "a.txt").write_text("three\n")
        self.git(self.repo, "commit", "-q", "-am", "third")
        self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(self.git(self.origin, "rev-parse", "feature").strip(), self.git(self.repo, "rev-parse", "HEAD").strip())

    def test_a_branch_cut_from_origin_main_is_pushed_under_its_own_name(self):
        self.git(self.repo, "checkout", "-q", "-b", "cut", "--track", "origin/main")  # its upstream is origin/main, which a bare `git push` refuses
        (self.repo / "a.txt").write_text("cut\n")
        self.git(self.repo, "commit", "-q", "-am", "on cut")
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cut", self.remote_branches())
        self.assertEqual(self.git(self.repo, "rev-parse", "--abbrev-ref", "@{u}").strip(), "origin/cut")

    def test_a_gh_failure_exits_non_zero_with_a_one_line_reason(self):
        result = self.run_open("--title", "T", "--body-file", str(self.body), extra_env={"FAKE_GH_FAIL": "1"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr.strip().splitlines()[-1], "[pr-open] ERROR: gh pr create failed")

    def test_the_base_branch_itself_is_refused(self):
        self.git(self.repo, "checkout", "-q", "main")
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 2)
        self.assertIn("is the base branch", result.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("gh")])

    def test_bad_arguments_exit_2(self):
        for args in ([], ["--title", "T"], ["--body-file", str(self.body)], ["--title", "T", "--body-file", str(self.dir / "missing")],
                     ["--edit", "x", "--body-file", str(self.body)], ["--edit", "7", "--body-file", str(self.body), "--base", "main"], ["--bogus"]):
            with self.subTest(args=args):
                result = self.run_open(*args)
                self.assertEqual(result.returncode, 2)
                self.assertTrue(result.stderr.strip().splitlines()[-1].startswith("[pr-open] ERROR: "), result.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("gh")])

    def test_edit_checks_then_reads_the_state_then_patches_the_body_through_gh_api(self):
        result = self.run_open("--edit", "7", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], "https://github.com/cartwmic/scratch/pull/7")
        calls = self.calls()
        self.assertTrue(calls[0].startswith("pr-body-check"))
        self.assertIn("[api] [repos/cartwmic/scratch/pulls/7]", calls[1])  # the state is read before the PATCH
        self.assertEqual(self.patches(), [calls[2]])
        self.assertIn("[api] [-X] [PATCH] [repos/cartwmic/scratch/pulls/7]", calls[2])
        self.assertNotIn("[pr] [edit]", calls[2])
        self.assertEqual(self.posted.read_text(), self.body.read_text())

    def test_an_open_pr_is_still_edited(self):
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "open false"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(self.posted.read_text(), self.body.read_text())

    def test_a_merged_pr_is_refused_and_not_patched(self):
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "closed true"})
        self.assertEqual(result.returncode, 2, result.stderr)
        last = result.stderr.strip().splitlines()[-1]
        self.assertTrue(last.startswith("[pr-open] ERROR: cartwmic/scratch#7 is merged"), last)
        self.assertIn("If you meant another repo, pass --repo OWNER/REPO", last)
        self.assertEqual(self.patches(), [])
        self.assertFalse(self.posted.exists())

    def test_a_closed_pr_is_refused_and_not_patched(self):
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "closed false"})
        self.assertEqual(result.returncode, 2, result.stderr)
        last = result.stderr.strip().splitlines()[-1]
        self.assertTrue(last.startswith("[pr-open] ERROR: cartwmic/scratch#7 is closed"), last)
        self.assertIn("If you meant another repo, pass --repo OWNER/REPO", last)
        self.assertEqual(self.patches(), [])
        self.assertFalse(self.posted.exists())

    def test_the_repo_taken_from_origin_is_named_on_stderr_in_both_modes(self):
        for args in (("--edit", "7"), ("--title", "T")):
            with self.subTest(args=args):
                result = self.run_open(*args, "--body-file", str(self.body))
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = [line for line in result.stderr.splitlines() if "taken from the origin of this directory" in line]
                self.assertEqual(len(lines), 1, result.stderr)
                self.assertIn("cartwmic/scratch", lines[0])

    def test_no_origin_line_when_repo_is_given(self):
        for args in (("--edit", "7"), ("--title", "T")):
            with self.subTest(args=args):
                result = self.run_open(*args, "--body-file", str(self.body), "--repo", "cartwmic/scratch")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("taken from the origin", result.stderr)

    def test_create_passes_the_title_to_the_body_check(self):
        self.run_open("--title", "A title", "--body-file", str(self.body))
        self.assertIn("[--title] [A title]", self.calls()[0])  # call 0 is the check, not gh pr create
        self.assertTrue(self.calls()[0].startswith("pr-body-check"))

    def test_edit_with_a_title_passes_it_to_the_body_check(self):
        self.run_open("--edit", "7", "--body-file", str(self.body), "--title", "New title")
        self.assertTrue(self.calls()[0].startswith("pr-body-check"))
        self.assertIn("[--title] [New title]", self.calls()[0])

    def test_every_body_check_call_names_the_repository(self):
        self.run_open("--edit", "7", "--body-file", str(self.body))
        for call in self.calls():
            if call.startswith("pr-body-check"):
                self.assertIn("[--repo] [", call)

    def test_edit_without_a_title_gives_the_body_check_none(self):
        self.run_open("--edit", "7", "--body-file", str(self.body))
        self.assertNotIn("--title", self.calls()[0])

    def test_edit_with_a_title_sets_it_too(self):
        self.run_open("--edit", "7", "--body-file", str(self.body), "--title", "New title")
        self.assertIn("[-f] [title=New title]", self.patches()[0])

    def test_a_refused_body_is_not_patched(self):
        self.body.write_text("REFUSEME\n")
        result = self.run_open("--edit", "7", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertIn("pr-body-check: FAIL", result.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("gh")])

    def test_edit_works_outside_a_git_repo_with_repo_named(self):
        elsewhere = self.dir / "elsewhere"
        elsewhere.mkdir()
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.dir), "FAKE_LOG": str(self.log), "FAKE_POSTED": str(self.posted)}
        result = subprocess.run(["sh", str(SCRIPT), "--edit", "7", "--repo", "cartwmic/other", "--body-file", str(self.body)],
                                cwd=elsewhere, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("repos/cartwmic/other/pulls/7", self.patches()[0])

    # -- the approved request: its Plane item and repository are filled in from it ---------------------------------------------------------

    def approve(self, repo="cartwmic/scratch"):
        """Stores a request as `change` does. Returns its `Intent:` line."""
        digest = "ab" * 32
        folder = self.dir / ".local/state/coordinator/intents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (digest + ".json")).write_text(json.dumps({"repo": repo, "source": "the owner's own words", "plane": "Plane: AGENT-7", "sha256": digest}, indent=2))
        return "Intent: %s\n" % digest

    def test_the_plane_line_and_the_repository_come_from_the_approved_request(self):
        intent = self.approve()
        elsewhere = self.dir / "elsewhere"
        elsewhere.mkdir()
        for name, typed in (("no Plane line", ""), ("an empty one", "Plane:\n"), ("another item", "Plane: AGENT-8\n"), ("another spelling", "PLANE: TBD\n"), ("the right one", "Plane: AGENT-7\n")):
            for mode, args in (("create", ("--title", "T")), ("edit", ("--edit", "7"))):
                with self.subTest(name, mode=mode):
                    result = self.run_open(*args, "--body-file", "-", stdin="What changed.\n\n" + typed + "Builder: m\n" + intent)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.posted.read_text(), "What changed.\n\nBuilder: m\nPlane: AGENT-7\n" + intent)
                    self.assertIn("repo cartwmic/scratch: taken from the approved request", result.stderr)
                    self.assertEqual(self.run_rows()[-1]["intent"], "ab" * 32)
        self.body.write_text(intent)
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.dir), "FAKE_LOG": str(self.log), "FAKE_POSTED": str(self.posted)}
        result = subprocess.run(["sh", str(SCRIPT), "--edit", "7", "--body-file", str(self.body)], cwd=elsewhere, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("repos/cartwmic/scratch/pulls/7", self.patches()[-1])

    def test_a_request_of_another_repository_never_changes_a_pull_request_of_this_one(self):
        self.body.write_text(self.approve("cartwmic/other"))
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 2)
        self.assertIn("this directory's origin is cartwmic/scratch, not cartwmic/other", result.stderr)
        for args, given in (((), "this directory's origin is cartwmic/scratch"), (("--repo", "cartwmic/scratch"), "--repo is cartwmic/scratch")):
            with self.subTest(args):
                result = self.run_open("--edit", "7", "--body-file", str(self.body), *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("the approved request in the Intent line is for cartwmic/other, but " + given, result.stderr)
        self.assertEqual(self.patches(), [])
        self.assertEqual(self.run_open("--edit", "7", "--body-file", str(self.body), "--repo", "Cartwmic/Other").returncode, 0)
        self.assertIn("/pulls/7", self.patches()[-1])

    def test_a_body_without_a_request_this_machine_knows_is_posted_as_typed(self):
        self.approve()
        for text in ("Plane: AGENT-8\nIntent: %s\n" % ("cd" * 32), "Plane: AGENT-8\nIntent: make it simple\n", "What changed.\n"):
            with self.subTest(text):
                self.body.write_text(text)
                self.assertEqual(self.run_open("--title", "T", "--body-file", str(self.body)).returncode, 0)
                self.assertEqual(self.posted.read_text(), text)

    # -- the known limits: two fields, and pr-open writes the section -----------------------------------------------------------------------

    def limited(self, *args, mode="create"):
        head = ("--title", "T") if mode == "create" else ("--edit", "7")
        return self.run_open(*head, "--body-file", str(self.body), *args)

    def test_each_limit_and_what_comes_next_is_written_into_the_section_on_create_and_on_edit(self):
        section = "\n## Known limits\n\n- Limit: The font has no emoji.\n  Next: whatever, maybe never\n- Limit: It is slow (see Known limits).\n  Next: nothing\n"
        for mode in ("create", "edit"):
            with self.subTest(mode):
                result = self.limited("--limit", "The font has no emoji.", "--next", "whatever, maybe never", "--limit=It is slow\n(see Known limits).", "--next=nothing", mode=mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.posted.read_text(), self.body.read_text() + section)
        self.assertTrue(self.calls()[0].startswith("pr-body-check"))

    def test_an_empty_or_missing_field_is_refused_by_name_before_anything_runs(self):
        cases = ((("--limit", "No emoji.", "--next", ""), "what comes next (--next) is empty"), (("--limit", "No emoji.", "--next", " \n"), "what comes next (--next) is empty"),
                 (("--limit", "No emoji.", "--next"), "what comes next (--next) is empty"), (("--limit", "No emoji."), "what comes next (--next) is missing after a --limit"),
                 (("--limit", "No emoji.", "--limit", "Slow.", "--next", "x"), "what comes next (--next) is missing after a --limit"),
                 (("--limit=", "--next", "x"), "the limit (--limit) is empty"), (("--limit", "--next", "No emoji."), "the limit (--limit) is empty"),
                 (("--limit", "x", "--next", "--title", "No emoji."), "what comes next (--next) is empty"), (("--limit", "x", "--next", "--title=No emoji."), "what comes next (--next) is empty"),
                 (("--limit", "x", "--next", "--draft"), "what comes next (--next) is empty"), (("--next", "x"), "the limit (--limit) is missing before a --next"))
        for mode in ("create", "edit"):
            for args, sentence in cases:
                with self.subTest(mode, args=args):
                    result = self.limited(*args, mode=mode)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("[pr-open] ERROR: " + sentence, result.stderr.strip().splitlines()[-1])
                    self.assertEqual((self.run_rows()[-1]["outcome"], sentence in self.run_rows()[-1]["reason"]), ("refused", True))
                    self.assertNotIn("emoji", result.stderr + self.run_rows()[-1]["reason"], "nobody has checked the words yet, and the log keeps them")
        self.assertEqual(self.calls(), [])
        self.assertNotIn("feature", self.remote_branches())

    def test_text_written_by_hand_is_posted_as_it_is_whatever_it_says(self):
        for body in (LABELLED, PERMANENT, "What.\n\n## Known limits\n- A gap (decision #4), later.\n"):
            for mode in ("create", "edit"):
                with self.subTest(body, mode=mode):
                    self.body.write_text(body)
                    result = self.limited(mode=mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.posted.read_text(), body)

    def test_a_text_that_starts_with_a_flag_goes_through_after_an_equals_sign(self):
        self.assertEqual(self.limited("--limit", "--slow is not there.", "--next=--limit=50 until fixed").returncode, 0)
        self.assertIn("- Limit: --slow is not there.\n  Next: --limit=50 until fixed\n", self.posted.read_text())

    def test_a_pair_joins_the_section_the_body_has(self):
        self.body.write_text("What.\n\n## Known limits\n\n- An old one.\n\n## Proven\nran it.")
        self.assertEqual(self.limited("--limit", "New.", "--next", "Later.").returncode, 0)
        self.assertEqual(self.posted.read_text(), "What.\n\n## Known limits\n\n- Limit: New.\n  Next: Later.\n\n- An old one.\n\n## Proven\nran it.\n")

    # -- the body is posted as written, and a copy is kept beside the PR's agent record --------------------------------

    def src_file(self, number):
        return self.dir / "srcs" / "cartwmic" / ("scratch#%s.src.md" % number)

    def test_the_body_is_posted_as_written_and_a_copy_is_kept_beside_the_record(self):
        text = "What changed.\n\n## Proven\n\n{{claim:0123456789abcdef}} is plain text here.\n"
        self.body.write_text(text)
        self.assertEqual(self.run_open("--title", "T", "--body-file", str(self.body)).returncode, 0)
        self.assertEqual((self.posted.read_text(), self.src_file(42).read_text()), (text, text))
        self.body.write_text(text + "More.\n")
        self.assertEqual(self.run_open("--edit", "42", "--body-file", str(self.body)).returncode, 0)
        self.assertEqual((self.posted.read_text(), self.src_file(42).read_text()), (text + "More.\n", text + "More.\n"))
        self.assertNotIn("--claims-out", self.log.read_text())
        self.assertNotIn("[--head]", [c for c in self.calls() if c.startswith("pr-body-check")][1])

    def test_an_edit_of_a_pr_with_no_copy_makes_none_and_a_refused_one_leaves_it_alone(self):
        self.assertEqual(self.run_open("--edit", "7", "--body-file", str(self.body)).returncode, 0)
        self.assertFalse((self.dir / "srcs").exists())
        self.src_file(7).parent.mkdir(parents=True)
        self.src_file(7).write_text("the earlier source\n")
        self.body.write_text("REFUSEME\n")
        self.assertEqual(self.run_open("--edit", "7", "--body-file", str(self.body)).returncode, 1)
        self.assertEqual(self.src_file(7).read_text(), "the earlier source\n")

    def test_a_source_that_cannot_be_written_after_the_pr_is_opened_is_a_failure_that_says_so(self):
        (self.dir / "blocker").write_text("a file where the folder should be\n")
        result = self.run_open("--title", "T", "--body-file", str(self.body), extra_env={"FAKE_SRC_DIR": str(self.dir / "blocker")})
        self.assertEqual(result.returncode, 2)
        last = result.stderr.strip().splitlines()[-1]
        self.assertTrue(last.startswith("[pr-open] ERROR: cartwmic/scratch#42 was opened, but its description source could not be written"), last)
        self.assertIn("pr-record src-path cartwmic/scratch#42", last)
        self.assertTrue([c for c in self.calls() if "[pr] [create]" in c])  # the PR does exist

    def test_a_create_with_no_pr_record_or_no_source_path_keeps_the_pr_and_says_no_source_was_kept(self):
        """pr-record may be absent or name no path: the PR is open, its URL is printed, the run exits 0."""
        stubs = {"pr-record absent": None, "src-path exits non-zero": "#!/bin/sh\n[ \"$1\" != src-path ] || exit 3\necho /records/$2.md\n",
                 "src-path prints nothing": "#!/bin/sh\n[ \"$1\" != src-path ] || exit 0\necho /records/$2.md\n"}
        for label, text in stubs.items():
            with self.subTest(case=label):
                self.log.unlink(missing_ok=True)
                if text is None:
                    (self.bin / "pr-record").unlink(missing_ok=True)
                else:
                    (self.bin / "pr-record").write_text(text)
                    (self.bin / "pr-record").chmod(0o755)
                result = self.run_open("--title", "T", "--body-file", str(self.body))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("/pull/42", result.stdout)
                self.assertIn("no description source was kept", result.stderr)
                self.assertTrue([c for c in self.calls() if "[pr] [create]" in c])
                self.assertEqual(self.posted.read_text(), self.body.read_text())
                self.assertFalse((self.dir / "srcs").exists())


    def test_an_unwritable_log_never_changes_the_outcome(self):
        (self.dir / ".local").write_text("a file where the state directory would be\n")
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)

    # -- pr-open's own run log: one line per run, written from the EXIT trap, whatever way the run ends ---------------------------------

    def run_rows(self):
        log = self.dir / ".local/state/pr-open/log.jsonl"  # HOME is the scratch directory
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_the_wrong_checkout_refusal_writes_a_log_line_that_names_the_origin_mismatch(self):
        """f1 on dotfiles#797: the refusal printed to stderr and was gone; the log is how Michael sees whether it still fires, and for which repo pair."""
        result = self.run_open("--title", "T", "--body-file", str(self.body), "--repo", "cartwmic/other")
        self.assertEqual(result.returncode, 2)
        (row,) = self.run_rows()
        self.assertEqual((row["mode"], row["repo"], row["pr"], row["outcome"], row["exit"]), ("create", "cartwmic/other", None, "refused", 2))
        self.assertTrue(row["reason"].startswith("this directory's origin is cartwmic/scratch, not cartwmic/other"), row["reason"])
        self.assertRegex(row["utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsInstance(row["duration_s"], int)

    def test_a_directory_with_no_origin_is_refused_and_logged(self):
        self.git(self.repo, "remote", "remove", "origin")
        result = self.run_open("--title", "T", "--body-file", str(self.body), "--repo", "cartwmic/scratch")
        self.assertEqual(result.returncode, 2)
        last = result.stderr.strip().splitlines()[-1]
        self.assertEqual(last, "[pr-open] ERROR: this directory has no git remote named origin, so nothing can be pushed for cartwmic/scratch")
        self.assertEqual(self.calls(), [])  # no check and no gh call
        self.assertNotIn("feature", self.remote_branches())  # nothing pushed
        (row,) = self.run_rows()
        self.assertEqual((row["outcome"], row["exit"], row["reason"]), ("refused", 2, last.split("ERROR: ")[1]))

    def test_a_created_pr_and_an_edit_each_write_a_line(self):
        self.run_open("--title", "T", "--body-file", str(self.body))
        self.run_open("--edit", "7", "--body-file", str(self.body))
        created, edited = self.run_rows()
        self.assertEqual((created["mode"], created["repo"], created["pr"], created["outcome"], created["exit"], created["reason"]),
                         ("create", "cartwmic/scratch", 42, "created", 0, ""))
        self.assertEqual((edited["mode"], edited["pr"], edited["outcome"], edited["exit"]), ("edit", 7, "edited", 0))

    def test_every_way_a_run_ends_writes_exactly_one_line(self):
        self.git(self.repo, "checkout", "-q", "-b", "other-branch")
        refused_body = self.dir / "refused.md"
        refused_body.write_text("REFUSEME\n")
        cases = (
            ("bad arguments", ("--bogus",), None, "failed", 2, "unknown argument"),
            ("a refused body", ("--title", "T", "--body-file", str(refused_body)), None, "refused", 1, "description or title was refused by pr-body-check"),
            ("a gh failure", ("--title", "T", "--body-file", str(self.body)), {"FAKE_GH_FAIL": "1"}, "failed", 2, "gh pr create failed"),
            ("a merged PR", ("--edit", "7", "--body-file", str(self.body)), {"FAKE_PR_INFO": "closed true"}, "refused", 2, "is merged"),
            ("a closed PR", ("--edit", "7", "--body-file", str(self.body)), {"FAKE_PR_INFO": "closed false"}, "refused", 2, "is closed"),
        )
        for name, args, env, outcome, code, why in cases:
            with self.subTest(name):
                before = len(self.run_rows())
                self.assertEqual(self.run_open(*args, extra_env=env).returncode, code)
                rows = self.run_rows()
                self.assertEqual(len(rows), before + 1)
                self.assertEqual((rows[-1]["outcome"], rows[-1]["exit"]), (outcome, code))
                self.assertIn(why, rows[-1]["reason"])

    def test_help_and_a_reason_with_quotes_leave_valid_json(self):
        before = len(self.run_rows())
        self.assertEqual(self.run_open("--help").returncode, 0)
        self.assertEqual(len(self.run_rows()), before)  # help is not a run
        self.run_open("--title", "T", "--body-file", str(self.body), "--repo", 'cartwmic/"odd"\\name')
        (row,) = self.run_rows()  # json.loads in run_rows would raise on a broken line
        self.assertEqual(row["outcome"], "refused")
        self.assertIn('not cartwmic/"odd"\\name:', row["reason"])  # quotes and backslashes in a reason survive the round trip

    def test_the_log_depends_on_the_exit_trap(self):
        """The refusal tests above must fail if the trap goes: the same refusal, run through a copy of pr-open with the trap line removed, writes nothing."""
        text = SCRIPT.read_text()
        self.assertEqual(text.count("\ntrap finish EXIT\n"), 1)
        mutant = self.dir / "pr-open-no-trap"
        mutant.write_text(text.replace("\ntrap finish EXIT\n", "\n"))
        env = {"PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.dir), "FAKE_LOG": str(self.log), "FAKE_POSTED": str(self.posted)}
        result = subprocess.run(["sh", str(mutant), "--title", "T", "--body-file", str(self.body), "--repo", "cartwmic/other"],
                                cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.run_rows(), [])


class ClaimsOnTheWorkComputer(Base):
    """There the body file is a source with claim tokens (coordinator rule proof-rendered), and the posted body is its expansion."""
    SCRIPT = WORK_SCRIPT

    SOURCE = "What changed.\n\n## Proven\n\n- {{claim:0123456789abcdef}}\n"

    def src_file(self, number):
        return self.dir / "srcs" / "cartwmic" / ("scratch#%s.src.md" % number)

    def test_create_posts_the_expansion_and_keeps_the_source_beside_the_record(self):
        self.body.write_text(self.SOURCE)
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[--claims-out]", self.calls()[0])
        self.assertEqual(self.posted.read_text(), "What changed.\n\n## Proven\n\n- EXPANDED\n")  # no token reaches GitHub
        self.assertEqual(self.src_file(42).read_text(), self.SOURCE)  # the source, once the PR has a number

    def test_a_refused_create_writes_no_source(self):
        self.body.write_text("REFUSEME {{claim:0123456789abcdef}}\n")
        self.assertEqual(self.run_open("--title", "T", "--body-file", str(self.body)).returncode, 1)
        self.assertFalse((self.dir / "srcs").exists())

    def test_edit_of_a_pr_that_has_a_source_uses_the_claims_form_at_the_prs_head(self):
        self.src_file(7).parent.mkdir(parents=True)
        self.src_file(7).write_text("the earlier source\n")
        self.body.write_text(self.SOURCE)
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "open false cafef00dcafef00dcafef00dcafef00dcafef00d"})
        self.assertEqual(result.returncode, 0, result.stderr)
        check = [c for c in self.calls() if c.startswith("pr-body-check")][0]
        self.assertIn("[--claims-out]", check)
        self.assertIn("[--head] [cafef00dcafef00dcafef00dcafef00dcafef00d]", check)  # the claims are held to the PR's head, not this directory's
        self.assertEqual(self.posted.read_text(), "What changed.\n\n## Proven\n\n- EXPANDED\n")
        self.assertEqual(self.src_file(7).read_text(), self.SOURCE)  # replaced

    def test_edit_that_brings_a_claim_token_opts_a_pr_with_no_source_into_the_claims_form(self):
        self.body.write_text(self.SOURCE)
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "open false cafef00dcafef00dcafef00dcafef00dcafef00d"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.src_file(7).read_text(), self.SOURCE)

    def test_edit_of_a_pr_with_no_source_and_no_token_is_the_plain_check_and_writes_no_source(self):
        """The cut-over: a PR opened before the claims form is not held to it by an edit."""
        result = self.run_open("--edit", "7", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--claims-out", self.calls()[0])
        self.assertNotIn("[--head]", self.calls()[0])
        self.assertEqual(self.posted.read_text(), self.body.read_text())
        self.assertFalse((self.dir / "srcs").exists())

    def test_claims_edit_of_a_merged_pr_is_refused_before_the_check_and_not_patched(self):
        self.body.write_text(self.SOURCE)
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "closed true cafef00dcafef00dcafef00dcafef00dcafef00d"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("cartwmic/scratch#7 is merged", result.stderr)
        self.assertEqual(self.patches(), [])
        self.assertFalse([c for c in self.calls() if c.startswith("pr-body-check")])

    def test_claims_edit_that_cannot_read_the_head_is_a_failure(self):
        self.body.write_text(self.SOURCE)
        result = self.run_open("--edit", "7", "--body-file", str(self.body))  # the fake state is "open false": no head
        self.assertEqual(result.returncode, 2)
        self.assertIn("could not read the head commit of cartwmic/scratch#7", result.stderr)
        self.assertEqual(self.patches(), [])

    def test_a_refused_claims_edit_is_not_patched_and_leaves_the_source_alone(self):
        self.src_file(7).parent.mkdir(parents=True)
        self.src_file(7).write_text("the earlier source\n")
        self.body.write_text("REFUSEME {{claim:0123456789abcdef}}\n")
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env={"FAKE_PR_INFO": "open false cafef00dcafef00dcafef00dcafef00dcafef00d"})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.patches(), [])
        self.assertEqual(self.src_file(7).read_text(), "the earlier source\n")


class LimitsOnTheWorkComputer(Base):
    """There known-limits-check still judges the body at create and at edit, before anything else."""
    SCRIPT = WORK_SCRIPT

    def test_a_limit_outside_the_section_is_refused_on_create_before_anything_runs(self):
        self.body.write_text(LABELLED)
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertIn('"Limits" written as a label', result.stderr)  # the check's own line says which line to fix
        last = result.stderr.strip().splitlines()[-1]
        self.assertIn("[pr-open] ERROR", last)
        self.assertIn("'## Known limits'", last)
        self.assertIn("nothing was created", last)
        self.assertEqual(self.calls(), [])  # not even pr-body-check ran
        self.assertNotIn("feature", self.remote_branches())

    def test_a_limit_outside_the_section_is_refused_on_edit_before_the_pr_is_read(self):
        self.body.write_text(LABELLED)
        result = self.run_open("--edit", "7", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing was changed", result.stderr)
        self.assertEqual(self.calls(), [])  # no pr-body-check, no state read, no PATCH

    def test_the_phrase_outside_the_section_is_refused(self):
        self.body.write_text("What changed.\n\nZero change on the runner (see Known limits).\n\n## Known limits\nNone\n")
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertIn('"known limit" appears outside', result.stderr)

    def test_a_decision_id_in_a_limit_is_refused(self):
        self.body.write_text("What.\n\n## Known limits\n- A gap, accepted as permanent (decision #4).\n")
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 1)
        self.assertIn("Permanent limits: #ID", result.stderr)

    def test_a_permanent_limit_opens_the_pr_with_the_record_pending(self):
        self.body.write_text(PERMANENT)
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("record not checked (pending)", result.stdout)
        self.assertEqual(self.posted.read_text(), PERMANENT)

    def test_a_body_with_no_limits_section_passes_the_check(self):
        result = self.run_open("--title", "T", "--body-file", str(self.body))
        self.assertEqual(result.returncode, 0, result.stderr)

    def record_dir(self, text):
        records = self.dir / "records"
        records.mkdir(exist_ok=True)
        if text is not None:
            (records / "cartwmic" ).mkdir(exist_ok=True)
            (records / "cartwmic/scratch#7.md").write_text(text)
        return {"FAKE_RECORD_DIR": str(records)}

    def test_edit_reads_the_record_when_it_exists(self):
        self.body.write_text(PERMANENT)
        env = self.record_dir("Permanent limits: #5989\nDecisions: #5989\n")
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("backed by the record", result.stdout)
        self.assertEqual(len(self.patches()), 1)

    def test_edit_refuses_a_record_that_lacks_the_permanent_line(self):
        self.body.write_text(PERMANENT)
        env = self.record_dir("Decisions: #5989\n")
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn('no "Permanent limits: #ID" line', result.stderr)
        self.assertEqual(self.patches(), [])

    def test_edit_with_no_record_file_yet_passes_with_it_pending(self):
        self.body.write_text(PERMANENT)
        env = self.record_dir(None)
        result = self.run_open("--edit", "7", "--body-file", str(self.body), extra_env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("record not checked (pending)", result.stdout)

    def limits_log(self):
        log = self.dir / ".local/state/known-limits-check/log.jsonl"  # the check's own log; HOME is the scratch directory
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_a_refusal_log_line_says_why_and_on_create_which_branch(self):
        self.body.write_text(LABELLED)
        self.run_open("--title", "T", "--body-file", str(self.body))
        (record,) = self.limits_log()
        self.assertEqual(record["outcome"], "refused")
        self.assertEqual(record["context"], {"caller": "pr-open", "mode": "create", "repo": "cartwmic/scratch", "head": "feature"})
        (problem,) = record["problems"]
        self.assertEqual((problem["rule"], problem["line"]), ("label", 3))
        self.assertIn('"Limits" written as a label', problem["message"])

    def test_an_edit_log_line_carries_the_pr_and_the_record_mode(self):
        self.body.write_text(LABELLED)
        self.run_open("--edit", "7", "--body-file", str(self.body))
        self.body.write_text(PERMANENT)
        self.run_open("--edit", "7", "--body-file", str(self.body))
        refused, ok = self.limits_log()
        self.assertEqual((refused["outcome"], refused["context"]["pr"], refused["context"]["mode"], "head" in refused["context"]), ("refused", "7", "edit", False))
        self.assertEqual((ok["outcome"], ok["record"], ok["permanent"], ok["problems"]), ("ok", "pending", 1, []))

    def test_a_missing_known_limits_check_is_a_could_not_run_error(self):
        result = self.run_open("--title", "T", "--body-file", str(self.body), extra_env={"KNOWN_LIMITS_CHECK": str(self.dir / "absent")})
        self.assertEqual(result.returncode, 2)
        self.assertIn("known-limits-check is not at", result.stderr)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
