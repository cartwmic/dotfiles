"""`VouchVerifierPort` adapter for the `unvouched-artifact` Stop rule: asks the vouch rule's public command and maps its answer (personal profile only).

The rule of what counts as vouched lives in one place, `hooks/shartifact_vouch.py` (shared with the PreToolUse publish gate and `shartifact-publish`). This adapter does not import it (design
principles §7: components never import each other): it runs `python3 shartifact_vouch.py state --path FILE | --artifact ID --budget S`, which prints one word, and maps that onto
`passed | draft | unvouched | unreadable`. A command that cannot be found (the work profile does not ship it), cannot start, times out, exits non-zero or prints another word is `unreadable`,
the same fail-open answer as a missing `vouch`.

`AGENT_CHECK_VOUCH_BIN` names the `vouch` command (default `~/.local/bin/vouch`); it is passed to the child as `SHARTIFACT_VOUCH_BIN`. `AGENT_CHECK_VOUCH_STATE_CMD` replaces the whole
state command (split like a shell line; the adapter appends `state --path|--artifact ... --budget ...`). Every call is bounded by the `budget_s` the engine gives it, which is never more than what is
left of the run's wall-clock deadline, so a slow `vouch` cannot make the Stop hook outlive its harness.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys

from agent_check.usecases.engine import VerifyResult

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYED_HOOKS = os.path.join(os.path.expanduser("~"), ".local/share/agent-harness/hooks")
_MARGIN_S = 0.3  # the child's own budget is this much shorter than the adapter's timeout, so the child kills a slow `vouch` itself instead of being killed and leaving it running
_ANSWERS = {"passed": VerifyResult.PASSED, "draft": VerifyResult.DRAFT, "unvouched": VerifyResult.UNVOUCHED, "unreadable": VerifyResult.UNREADABLE}


def _state_command() -> list[str]:
    """The command that prints a vouch state. Looked up next to this package first (the source tree, or the deployed copy of it), then in the deployed hooks directory, so a worktree never runs an older copy from $HOME."""
    override = os.environ.get("AGENT_CHECK_VOUCH_STATE_CMD")
    if override:
        return shlex.split(override)
    for hooks in (os.path.join(_HERE, "..", "..", "hooks"), _DEPLOYED_HOOKS):
        script = os.path.join(hooks, "shartifact_vouch.py")
        if os.path.isfile(script):
            return [sys.executable, script]
    return [sys.executable, os.path.join(_DEPLOYED_HOOKS, "shartifact_vouch.py")]  # not installed: the run fails to find it and the answer is unreadable


class VouchCliVerifier:
    def _ask(self, target: str, budget_s: float) -> VerifyResult:
        env = dict(os.environ)
        if os.environ.get("AGENT_CHECK_VOUCH_BIN"):
            env["SHARTIFACT_VOUCH_BIN"] = os.environ["AGENT_CHECK_VOUCH_BIN"]  # the shared rule reads the vouch command from here
        timeout = max(0.05, budget_s)
        argv = [*_state_command(), "state", target, "--budget", str(max(0.05, timeout - _MARGIN_S))]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        except (OSError, subprocess.SubprocessError):
            return VerifyResult.UNREADABLE
        if done.returncode != 0:
            return VerifyResult.UNREADABLE
        return _ANSWERS.get(done.stdout.strip(), VerifyResult.UNREADABLE)

    def verify_path(self, path: str, budget_s: float) -> VerifyResult:
        return self._ask(f"--path={path}", budget_s)

    def verify_artifact(self, artifact_id: str, budget_s: float) -> VerifyResult:
        return self._ask(f"--artifact={artifact_id}", budget_s)
