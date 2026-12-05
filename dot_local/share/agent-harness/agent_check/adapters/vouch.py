"""`VouchVerifierPort` adapter for the `unvouched-artifact` Stop rule: asks the real `vouch` CLI and the shartifacts host (personal profile only).

The rule of what counts as vouched lives in one place, `hooks/shartifact_vouch.py` (shared with the PreToolUse publish gate and `shartifact-publish`); this adapter only
maps its answers onto `passed | draft | unvouched | unreadable`. `AGENT_CHECK_VOUCH_BIN` names the `vouch` command (default `~/.local/bin/vouch`).
Every call is bounded by the `budget_s` the engine gives it, which is never more than what is left of the run's wall-clock deadline, so a slow `vouch` cannot make the Stop hook outlive its harness.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Any

from agent_check.usecases.engine import VerifyResult

_HOOKS = os.path.join(os.path.expanduser("~"), ".local/share/agent-harness/hooks")


def _shared() -> Any:
    """The shared vouch rule. Looked up next to this package first (the source tree, or the deployed copy of it), then in the deployed hooks directory, so a worktree never loads an older copy from $HOME, so tests and the real install load the same file."""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.environ.get("AGENT_CHECK_VOUCH_LIB"), os.path.join(here, "..", "..", "hooks"), _HOOKS):
        if candidate and os.path.isfile(os.path.join(candidate, "shartifact_vouch.py")):
            if candidate not in sys.path:
                sys.path.insert(0, candidate)
            break
    import shartifact_vouch  # type: ignore[import-not-found]

    return shartifact_vouch


class VouchCliVerifier:
    def __init__(self) -> None:
        override = os.environ.get("AGENT_CHECK_VOUCH_BIN")
        if override:
            os.environ["SHARTIFACT_VOUCH_BIN"] = override  # the shared module reads the vouch command from here
        self.sv = _shared()

    def verify_path(self, path: str, budget_s: float) -> VerifyResult:
        expanded = self.sv.expand(path)
        if not os.path.isfile(expanded):
            return VerifyResult.UNVOUCHED  # a hand-off that names a file which does not exist is not a vouched one
        try:
            passed = self.sv.vouch_verify(expanded, budget_s)
        except self.sv.Unreadable:
            return VerifyResult.UNREADABLE
        return VerifyResult.PASSED if passed else VerifyResult.UNVOUCHED

    def verify_artifact(self, artifact_id: str, budget_s: float) -> VerifyResult:
        started = time.monotonic()
        try:
            art = self.sv.fetch_artifact(artifact_id, budget_s)
            if self.sv.is_draft(art["title"]):
                return VerifyResult.DRAFT
            if art["kind"] == "file":
                return VerifyResult.UNVOUCHED
            found = self.sv.split_marker(art["content"]) if isinstance(art["content"], str) else None
            if not found:
                return VerifyResult.UNVOUCHED
            left = budget_s - (time.monotonic() - started)  # the fetch and the check share one budget, not one each
            if left <= 0.05:
                return VerifyResult.UNREADABLE
            ok, _reason = self.sv.check_content(art["content"], left, raise_unreadable=True)  # a missing `vouch` or a timeout is the verifier's failure (unreadable), not an unvouched page
            return VerifyResult.PASSED if ok else VerifyResult.UNVOUCHED
        except self.sv.Unreadable:
            return VerifyResult.UNREADABLE
