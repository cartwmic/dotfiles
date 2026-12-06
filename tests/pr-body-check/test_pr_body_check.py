"""Black-box test for dot_local/bin/executable_pr-body-check.tmpl (its work render), the shim the merge chains run before a merge or a PR body edit.

The shim execs `node` on $HOME/git/coordinator/scripts/pr-body-check.ts. Here HOME is a scratch directory that holds that path,
`node` is a stand-in that calls `gh` the way the real check reads a PR, and `gh` records the environment it was started with.
Nothing reaches GitHub, the coordinator checkout or the real home directory.

    python3 -m unittest discover -s tests/pr-body-check -v
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "dot_local/bin/executable_pr-body-check.tmpl"


def render_shim(profile):
    """The shim as chezmoi renders it for `profile` (it is a template: the personal render adds the Plane gate), in a temp file that lives until the process ends."""
    done = subprocess.run(["chezmoi", "execute-template", "--override-data", '{"profile": "%s"}' % profile], input=TEMPLATE.read_text(), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    out = Path(tempfile.mkdtemp(prefix="pr-body-check-render-")) / "pr-body-check"
    out.write_text(done.stdout)
    return out


SHIM = render_shim("axon-work-computer")  # the work render is the shim as it was before the Plane gate: every test below is about that behaviour (tests/pr-body-check/test_plane_gate.py covers personal)

FAKE_GH = r'''#!/bin/sh
printf 'urgent=%s caller=%s\n' "${GH_URGENT-unset}" "${GH_CALLER-unset}" >> "$FAKE_GH_ENV_LOG"
exit 0
'''

FAKE_CI_MAIN_STATUS = r'''#!/bin/sh
# Stands in for ci-main-status: records its arguments, and exits as FAKE_THREADS_EXIT says (default 0).
echo "$*" >> "$FAKE_THREADS_LOG"
echo "fake ci-main-status said: unresolved"
exit "${FAKE_THREADS_EXIT:-0}"
'''

FAKE_STACK_MAP_CHECK = r'''#!/bin/sh
# Stands in for stack-map-merge-check: records its arguments in the order log, and exits as FAKE_STACK_MAP_EXIT says (default 0).
echo "stack-map-merge-check $*" >> "$FAKE_ORDER_LOG"
echo "fake stack-map-merge-check said: refused"
exit "${FAKE_STACK_MAP_EXIT:-0}"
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

FAKE_NODE = r'''#!/bin/sh
# Stands in for node. The real check reads the PR through gh, so this makes the same kind of gh call.
exec gh pr view 1 --repo cartwmic/dotfiles --json body
'''


class ShimGhEnvironment(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pr-body-check-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        (self.bin / "agent-refuse").symlink_to(ROOT / "dot_local/bin/executable_agent-refuse")  # the shims refuse through it
        for name, text in (("gh", FAKE_GH), ("node", FAKE_NODE), ("public-text-check", FAKE_PUBLIC_TEXT_CHECK)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        (self.bin / "ci-main-status").write_text(FAKE_CI_MAIN_STATUS, encoding="utf-8")
        (self.bin / "ci-main-status").chmod(0o755)
        (self.bin / "stack-map-merge-check").write_text(FAKE_STACK_MAP_CHECK, encoding="utf-8")
        (self.bin / "stack-map-merge-check").chmod(0o755)
        self.threads_log = self.dir / "threads.log"
        self.order_log = self.dir / "order.log"
        self.home = self.dir / "home"
        (self.home / "git/coordinator/scripts").mkdir(parents=True)
        (self.home / "git/coordinator/scripts/pr-body-check.ts").write_text("// stand-in: the fake node does not read it\n", encoding="utf-8")
        self.env_log = self.dir / "gh-env.log"

    def run_shim(self):
        # Built from scratch, so no GH_URGENT or GH_CALLER leaks in from the shell that runs the tests.
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_GH_ENV_LOG": str(self.env_log), "FAKE_ORDER_LOG": str(self.order_log)}
        return subprocess.run(["sh", str(SHIM), "cartwmic/dotfiles", "1"], env=env, capture_output=True, text=True, timeout=60)

    def test_the_gh_call_made_under_the_shim_is_urgent_and_names_the_check(self):
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.env_log.read_text(encoding="utf-8").splitlines(), ["urgent=1 caller=pr-body-check"])


class ShimThreadCheck(ShimGhEnvironment):
    """After the body check passes on `pr-body-check REPO PR`, the shim runs `ci-main-status --threads REPO PR` (playbook 580f3e02 step 3)."""

    def shim(self, *args, node_exit=0, threads_exit=0, stack_map_exit=0, env_extra=None):
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_GH_ENV_LOG": str(self.env_log),
               "FAKE_THREADS_LOG": str(self.threads_log), "FAKE_THREADS_EXIT": str(threads_exit),
               "FAKE_ORDER_LOG": str(self.order_log), "FAKE_STACK_MAP_EXIT": str(stack_map_exit), **(env_extra or {})}
        (self.bin / "node").write_text("#!/bin/sh\necho body-check >> \"$FAKE_ORDER_LOG\"\nexit %d\n" % node_exit, encoding="utf-8")
        return subprocess.run(["sh", str(SHIM), *args], env=env, capture_output=True, text=True, timeout=60)

    def threads_calls(self):
        return self.threads_log.read_text(encoding="utf-8").splitlines() if self.threads_log.exists() else []

    def test_a_merge_chain_check_runs_the_thread_check_on_the_same_repo_and_pr(self):
        result = self.shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.threads_calls(), ["--threads cartwmic/dotfiles 12"])

    def test_an_unresolved_thread_fails_the_check_with_the_thread_check_output(self):
        result = self.shim("cartwmic/dotfiles", "12", threads_exit=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fake ci-main-status said: unresolved", result.stdout)

    def test_a_failed_body_check_stops_before_the_thread_check_and_keeps_its_exit_code(self):
        result = self.shim("cartwmic/dotfiles", "12", node_exit=1)
        self.assertEqual(result.returncode, 1)
        result = self.shim("cartwmic/dotfiles", "12", node_exit=2)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.threads_calls(), [])

    def test_a_check_before_a_review_round_does_not_read_threads(self):
        self.assertEqual(self.shim("cartwmic/dotfiles", "12", "--skip-intent-review").returncode, 0)
        self.assertEqual(self.threads_calls(), [])

    def test_a_body_only_check_does_not_read_threads(self):
        self.assertEqual(self.shim("--body-file", "/tmp/pr-body.x").returncode, 0)
        self.assertEqual(self.shim("cartwmic/dotfiles", "12", "--body-file", "/tmp/pr-12-body.x").returncode, 0)
        self.assertEqual(self.threads_calls(), [])

    def test_a_form_with_no_repo_and_pr_pair_does_not_read_threads(self):
        for args in (["--pr", "12", "--repo", "cartwmic/dotfiles"], ["cartwmic/dotfiles"], ["cartwmic/dotfiles", "x"]):
            self.assertEqual(self.shim(*args).returncode, 0, args)
        self.assertEqual(self.threads_calls(), [])

    def test_the_merge_form_reads_the_pr_text_for_private_details_before_any_other_check(self):
        log = self.dir / "ptc.log"
        env = {"FAKE_PTC_LOG": str(log)}
        for repo, expected in (("cartwmic/dotfiles", "cartwmic/dotfiles"), ("dotfiles", "cartwmic/dotfiles"), ("cartwmic/loop-engine", "cartwmic/loop-engine")):
            log.unlink(missing_ok=True)
            self.assertEqual(self.shim(repo, "12", env_extra=env).returncode, 0, repo)
            self.assertEqual(log.read_text().splitlines(), ["public-text-check [--repo] [%s] [--pr] [12] [--caller] [pr-body-check]" % expected])
        for args in (("cartwmic/dotfiles", "12", "--skip-intent-review"), ("--body-file", "/tmp/pr-body.x"), ("cartwmic/dotfiles",)):
            log.unlink(missing_ok=True)
            self.shim(*args, env_extra=env)
            self.assertFalse(log.exists(), args)  # only the merge form reads the PR's commits and title

    def test_a_refusal_or_a_failure_of_the_private_detail_check_stops_the_merge_check_and_a_missing_one_is_127(self):
        for code in (1, 2):
            self.order_log.unlink(missing_ok=True)
            result = self.shim("cartwmic/dotfiles", "12", env_extra={"FAKE_PTC_EXIT": str(code)})
            self.assertEqual(result.returncode, code)
            self.assertNotIn("body-check", self.order())
        (self.bin / "public-text-check").unlink()
        result = self.shim("cartwmic/dotfiles", "12")
        self.assertEqual(result.returncode, 127)
        self.assertIn("public-text-check is not on PATH", result.stderr)
        self.assertEqual(self.shim("cartwmic/dotfiles", "12", "--skip-intent-review").returncode, 0)

    def order(self):
        return self.order_log.read_text(encoding="utf-8").splitlines() if self.order_log.exists() else []

    def test_a_dotfiles_merge_chain_check_builds_the_stack_map_page_before_the_body_check(self):
        for repo in ("cartwmic/dotfiles", "dotfiles"):
            self.order_log.unlink(missing_ok=True)
            result = self.shim(repo, "12")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.order(), ["stack-map-merge-check %s 12" % repo, "body-check"], repo)

    def test_a_refused_page_build_stops_the_chain_before_the_body_check_and_keeps_its_exit_code(self):
        for code in (1, 2):
            self.order_log.unlink(missing_ok=True)
            result = self.shim("cartwmic/dotfiles", "12", stack_map_exit=code)
            self.assertEqual(result.returncode, code)
            self.assertIn("fake stack-map-merge-check said: refused", result.stdout)
            self.assertEqual(self.order(), ["stack-map-merge-check cartwmic/dotfiles 12"])
        self.assertEqual(self.threads_calls(), [])

    def test_a_missing_page_check_fails_a_dotfiles_merge_check_and_never_skips(self):
        (self.bin / "stack-map-merge-check").unlink()
        result = self.shim("cartwmic/dotfiles", "12")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.order(), [])

    def test_another_repo_and_the_forms_without_a_merge_pair_skip_the_page_build(self):
        self.assertEqual(self.shim("acme/app", "12").returncode, 0)
        self.assertEqual(self.shim("cartwmic/coordinator", "12").returncode, 0)
        self.assertEqual(self.shim("cartwmic/dotfiles", "12", "--skip-intent-review").returncode, 0)
        self.assertEqual(self.shim("cartwmic/dotfiles", "12", "--body-file", "/tmp/pr-12-body.x").returncode, 0)
        self.assertEqual(self.shim("--pr", "12", "--repo", "cartwmic/dotfiles").returncode, 0)
        self.assertEqual([line for line in self.order() if line.startswith("stack-map-merge-check")], [])


class ShimOlderCoordinatorCheckout(ShimGhEnvironment):
    """`pr-open` passes `--repo R` with `--body-file` and no `--pr`. A current coordinator check reads that; an older one (usage `--pr N [--repo R]`) answers with a usage error."""

    OLD_USAGE = "const USAGE = 'usage: pr-body-check.ts <repo> <pr>   or   pr-body-check.ts --body-file F [--files-file F | --pr N [--repo R] | --base REF] [--title T]';\n"
    NEW_USAGE = "const USAGE = 'usage: pr-body-check.ts <repo> <pr>   or   pr-body-check.ts --body-file F [--files-file F | --pr N | --base REF] [--repo R] [--title T]';\n"

    def shim(self, usage, *args):
        (self.home / "git/coordinator/scripts/pr-body-check.ts").write_text(usage, encoding="utf-8")
        (self.bin / "node").write_text('#!/bin/sh\nshift 3\necho "$*" > "$FAKE_NODE_ARGS"\n', encoding="utf-8")  # drops the two node flags and the script path
        self.node_args = self.dir / "node-args.log"
        env = {"PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.home), "FAKE_NODE_ARGS": str(self.node_args), "FAKE_ORDER_LOG": str(self.order_log)}
        return subprocess.run(["sh", str(SHIM), *args], env=env, capture_output=True, text=True, timeout=60)

    def test_an_older_check_gets_the_edit_and_create_forms_without_the_repo_flag_and_stderr_says_so(self):
        for args, expect in (
            (("--repo", "cartwmic/dotfiles", "--body-file", "/tmp/pr-12-body.x"), "--body-file /tmp/pr-12-body.x"),
            (("--repo", "cartwmic/dotfiles", "--body-file", "/tmp/b", "--base", "origin/main", "--title", "A title"), "--body-file /tmp/b --base origin/main --title A title"),
            (("--repo=cartwmic/dotfiles", "--body-file", "/tmp/b", "--claims-out", "/tmp/o", "--head", "abc"), "--body-file /tmp/b --claims-out /tmp/o --head abc"),
        ):
            result = self.shim(self.OLD_USAGE, *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.node_args.read_text(encoding="utf-8").strip(), expect)
            self.assertIn("older than the --repo form", result.stderr)

    def test_a_current_check_gets_every_argument_untouched(self):
        args = ("--repo", "cartwmic/dotfiles", "--body-file", "/tmp/pr-12-body.x", "--title", "T")
        result = self.shim(self.NEW_USAGE, *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.node_args.read_text(encoding="utf-8").strip(), " ".join(args))
        self.assertNotIn("older than", result.stderr)

    def test_a_comment_that_reads_like_the_old_usage_does_not_make_a_current_check_look_old(self):
        args = ("--repo", "cartwmic/dotfiles", "--body-file", "/tmp/b")
        result = self.shim("  /** The files of an existing PR (--pr N [--repo R]). */\n" + self.NEW_USAGE, *args)
        self.assertEqual(self.node_args.read_text(encoding="utf-8").strip(), " ".join(args))
        self.assertNotIn("older than", result.stderr)

    def test_the_forms_that_pair_repo_with_pr_are_never_changed_for_an_older_check(self):
        for args in (("--body-file", "/tmp/b", "--pr", "12", "--repo", "cartwmic/dotfiles"), ("--body-file", "/tmp/b"), ("cartwmic/dotfiles", "12", "--skip-intent-review")):
            result = self.shim(self.OLD_USAGE, *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self.node_args.read_text(encoding="utf-8").strip(), " ".join(args), args)


if __name__ == "__main__":
    unittest.main()
