from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from agent_check.domain.models import omit_changed_text
from agent_check.domain.promise_check import (
    DEFAULT_CODEX_MODEL,
    JudgeVerdict,
    build_backing_match_prompt,
    build_promise_prompt,
    parse_judge_verdict,
)


INTERNAL_ENV_KEY = "AGENT_CHECK_INTERNAL"
DEFAULT_CODEX_TIMEOUT_S = 12.0


class CodexPromiseJudgeAdapter:
    def __init__(
        self,
        *,
        codex_bin: Optional[str] = None,
        model: Optional[str] = None,
        timeout_s: float = DEFAULT_CODEX_TIMEOUT_S,
        deadline_at: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.codex_bin = codex_bin or os.environ.get("AGENT_CHECK_CODEX_BIN") or "codex"
        self.model = model or os.environ.get("AGENT_CHECK_CODEX_MODEL") or DEFAULT_CODEX_MODEL
        self.timeout_s = timeout_s
        self.deadline_at = deadline_at
        self._clock = clock

    def _effective_timeout(self) -> float:
        if self.deadline_at is None:
            return self.timeout_s
        remaining = self.deadline_at - self._clock()
        if remaining <= 0.5:
            raise TimeoutError("empty-promise codex deadline exhausted")
        return min(self.timeout_s, remaining)

    def _ask(self, prompt: str) -> JudgeVerdict:
        t0 = self._clock()
        timeout = self._effective_timeout()
        fd, out_path = tempfile.mkstemp(prefix="agent-check-codex-", suffix=".txt")
        os.close(fd)
        env = dict(os.environ)
        env[INTERNAL_ENV_KEY] = "1"
        try:
            proc = subprocess.run(
                [
                    self.codex_bin,
                    "exec",
                    "-m",
                    self.model,
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "-s",
                    "read-only",
                    "-c",
                    "features.codex_hooks=false",
                    "-o",
                    out_path,
                    "-",
                ],
                input=prompt,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
            raw = Path(out_path).read_text(encoding="utf-8").strip() if Path(out_path).exists() else ""
            if proc.returncode != 0 and not raw:
                tail = (proc.stderr or "").strip().splitlines()
                detail = tail[-1][:160] if tail else f"exit {proc.returncode}"
                raise RuntimeError(f"codex exec failed: {detail}")
            answer, promise = parse_judge_verdict(raw)
            return JudgeVerdict(
                answer=answer,
                model=self.model,
                duration_ms=int((self._clock() - t0) * 1000),
                promise=promise,
            )
        finally:
            try:
                os.unlink(out_path)
            except OSError:
                pass

    def is_standing_promise(self, reply_text: str) -> JudgeVerdict:
        return self._ask(build_promise_prompt(omit_changed_text(reply_text)))

    def backing_matches(
        self,
        reply_text: str,
        backings: Sequence[str],
        follow_up_reply: str = "",
        promise: str = "",
    ) -> JudgeVerdict:
        return self._ask(build_backing_match_prompt(
            omit_changed_text(reply_text), [omit_changed_text(b) for b in backings],
            omit_changed_text(follow_up_reply), omit_changed_text(promise),
        ))
