"""The merge hook ties the gate's `--pr N` to the pull request `gh pr merge` merges."""
import os
import sys
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/hooks"
sys.path.insert(0, str(HOOKS))
import bash_rules  # noqa: E402

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)

CONTEXT = bash_rules.Context(tool="Bash", profile="personal", env={}, cwd="/work", read_file={}.get,
                             origin_of=lambda directory: None, container=False, coordinator_repo=None, platform="linux")
HEAD = "a" * 40


def check(text):
    return bash_rules.check(text, CONTEXT)


class GatePrBinding(unittest.TestCase):
    def test_a_gate_for_one_pull_request_does_not_merge_another(self):
        message = check(f"ci-main-status --merge-gate cartwmic/agent-kit --pr 5 && pr-body-check cartwmic/agent-kit 7 && gh pr merge 7 --squash --match-head-commit {HEAD}")
        self.assertIsNotNone(message)
        self.assertIn("5", message)
        self.assertIn("7", message)

    def test_a_gate_and_a_merge_naming_the_same_pull_request_pass(self):
        self.assertIsNone(check(f"ci-main-status --merge-gate cartwmic/agent-kit --pr 5 && pr-body-check cartwmic/agent-kit 5 && gh pr merge 5 --squash --match-head-commit {HEAD}"))

    def test_a_gate_with_no_pr_passes_as_before(self):
        self.assertIsNone(check("ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge 5 --squash -R cartwmic/dotfiles"))


if __name__ == "__main__":
    unittest.main()
