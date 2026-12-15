"""OpenRouter System One decision-model HTTP adapter (Python stdlib only)."""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from agent_check.domain.models import DecisionVerdict, ManyVerdict, validate_model


DEFAULT_API_BASE = "https://openrouter.ai/api/v1/systemone"
DEFAULT_TIMEOUT_S = 5.0
# `agent-check stop` and `bench` retry one transient failure. One attempt may take this long, and the whole call (every attempt, plus the key
# lookup for `stop`) must end by DEFAULT_DEADLINE_S, so a hook that waits on the CLI knows its worst case.
STOP_TIMEOUT_S = 8.0
DEFAULT_DEADLINE_S = 20.0
# No retry unless this much of the deadline is left, and no attempt at all when less than the floor is.
RETRY_MIN_REMAINING_S = 0.5
ATTEMPT_MIN_REMAINING_S = 0.05
# drex-max caps one request at 16 questions; the naming batches use the same size.
MAX_MANY_QUESTIONS = 16
DEFAULT_OP_REF = "op://developer/OpenRouter key - eval-system-one/credential"
INPUT_USD_PER_M = {
    "liquid/d1.3-ultra": 0.042,
    "nace-ai/drex-max": 0.05,
    "nace-ai/drex-max-v2": 0.06,
    "baseten/elephant-1": 0.05,
}


class TransientError(RuntimeError):
    """A failure that a second try can fix: a read or connect timeout, a dropped connection, a TLS fault or an HTTP 5xx.

    It is a RuntimeError, so every caller that catches RuntimeError still does. A 4xx, bad JSON and a bad response shape are plain RuntimeErrors."""


# Transient by exception TYPE (isinstance, never the message): a timeout, any connection error (reset, refused, aborted, remote disconnect),
# a TLS fault, or an HTTP protocol fault while reading the body (IncompleteRead, BadStatusLine).
_TRANSIENT_TYPES = (TimeoutError, socket.timeout, ConnectionError, ssl.SSLError, http.client.HTTPException)

# The one HTTP 422 whose body is kept: the prompt is over the model's input limit. Its message is fixed (INPUT_LIMIT_DIAGNOSTIC) and matched
# exactly by merge-gate.ts. The body is read only up to INPUT_LIMIT_BODY_MAX bytes.
INPUT_LIMIT_DIAGNOSTIC = "openrouter HTTP 422: prompt over the model's input limit"
INPUT_LIMIT_BODY_MAX = 4096
_INPUT_LIMIT_MESSAGE = re.compile(
    r"The prompt for question `q[0-9]{1,2}` is over the model's input limit of [0-9]{1,9} tokens, images included, or [0-9]{1,12} bytes of text\."
)
_INPUT_LIMIT_PARAM = re.compile(r"questions\.q[0-9]{1,2}")
_INPUT_LIMIT_PREFIX = "HTTP 422: "


class InputLimitError(RuntimeError):
    """The matched input-limit 422. Its message is INPUT_LIMIT_DIAGNOSTIC and nothing else. `local_body` is the complete provider body, for the
    local action row only: never print, log, or put it in a message."""

    def __init__(self, local_body: str) -> None:
        super().__init__(INPUT_LIMIT_DIAGNOSTIC)
        self.local_body = local_body


def _no_duplicate_keys(pairs: List[Tuple[str, object]]) -> dict:
    """object_pairs_hook: a JSON object that repeats a key is malformed, so the whole body is refused."""
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def _input_limit_body(exc: urllib.error.HTTPError) -> Optional[str]:
    """The complete body of an HTTP 422 that is exactly the input-limit answer, else None. Any doubt (other code, unreadable, oversized,
    malformed, other keys or text) is None, and the caller keeps the generic error. The body is never read past INPUT_LIMIT_BODY_MAX bytes."""
    try:
        if exc.code != 422:
            return None
        raw = exc.read(INPUT_LIMIT_BODY_MAX + 1)
        if not raw or len(raw) > INPUT_LIMIT_BODY_MAX:
            return None
        text = raw.decode("utf-8")
        outer = json.loads(text, object_pairs_hook=_no_duplicate_keys)
        if not isinstance(outer, dict) or set(outer) != {"error"}:
            return None
        head = outer["error"]
        if not isinstance(head, dict) or set(head) != {"message", "code"}:
            return None
        code, message = head["code"], head["message"]
        if type(code) is not int or code != 422 or not isinstance(message, str) or not message.startswith(_INPUT_LIMIT_PREFIX):
            return None
        inner = json.loads(message[len(_INPUT_LIMIT_PREFIX) :], object_pairs_hook=_no_duplicate_keys)
        if not isinstance(inner, dict) or set(inner) != {"error"}:
            return None
        detail = inner["error"]
        if not isinstance(detail, dict) or set(detail) != {"message", "type", "param", "code"}:
            return None
        if detail["type"] != "invalid_request_error" or detail["code"] is not None:
            return None
        if not isinstance(detail["message"], str) or not _INPUT_LIMIT_MESSAGE.fullmatch(detail["message"]):
            return None
        if not isinstance(detail["param"], str) or not _INPUT_LIMIT_PARAM.fullmatch(detail["param"]):
            return None
        return text
    except Exception:
        return None


def classify_error(exc: BaseException) -> RuntimeError:
    """Turn what urllib raised into a TransientError or a plain RuntimeError (the caller raises it `from exc`).

    HTTPError subclasses URLError, so it is sorted first: a 5xx is transient and every 4xx is final. The matched input-limit 422 is an
    InputLimitError (a plain RuntimeError, so it is never retried)."""
    if isinstance(exc, urllib.error.HTTPError):
        body = _input_limit_body(exc)
        if body is not None:
            return InputLimitError(body)
        msg = f"openrouter HTTP {exc.code}"
        return TransientError(msg) if exc.code >= 500 else RuntimeError(msg)
    msg = f"openrouter request failed: {exc}"
    if isinstance(exc, urllib.error.URLError):
        return TransientError(msg) if isinstance(exc.reason, _TRANSIENT_TYPES) else RuntimeError(msg)
    if isinstance(exc, _TRANSIENT_TYPES):
        return TransientError(msg)
    return RuntimeError(msg)


def _resolve_api_key() -> str:
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    if os.environ.get("AGENT_CHECK_DISABLE_OP") == "1":
        return ""
    helper = Path(
        os.environ.get(
            "AGENT_CHECK_OP_HELPER",
            str(Path.home() / ".local/user_scripts/op_read_cached.sh"),
        )
    )
    if not helper.is_file() or not os.access(helper, os.X_OK):
        return ""
    ref = os.environ.get("AGENT_CHECK_OP_REF", DEFAULT_OP_REF)
    try:
        res = subprocess.run(
            [str(helper), ref],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        return ""
    return ""


class OpenRouterDecisionAdapter:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.api_key = api_key if api_key is not None else _resolve_api_key()
        self.api_base = (api_base or os.environ.get("OPENROUTER_API_BASE") or DEFAULT_API_BASE).rstrip("/")
        self.timeout_s = timeout_s

    def _post(self, model: str, questions: Dict[str, str], text: str, timeout_s: Optional[float]) -> Tuple[dict, int, int, float]:
        """One System One request with the given questions (key -> instructions). Returns the answers, input and output tokens, and the cost in USD."""
        validate_model(model)
        if not self.api_key:
            raise RuntimeError("missing OPENROUTER_API_KEY")

        payload = json.dumps(
            {
                "model": model,
                "state": {"text": text},
                "questions": {
                    key: {
                        "type": "noul",
                        "instructions": instructions,
                        "criteria": {
                            "true": "yes, the condition holds",
                            "false": "no, the condition does not hold",
                        },
                    }
                    for key, instructions in questions.items()
                },
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            self.api_base,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s if timeout_s is None else timeout_s) as resp:
                raw = resp.read().decode("utf-8")
        except Exception as exc:
            raise classify_error(exc) from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("openrouter returned invalid JSON") from exc

        usage = data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
        in_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        raw_cost = usage.get("cost")
        if isinstance(raw_cost, (int, float)):
            cost_usd = float(raw_cost)
        else:
            cost_usd = round((in_tok / 1_000_000.0) * INPUT_USD_PER_M.get(model, 0.05), 8)

        # OpenRouter TypeSafe System One schema: {answers: {q1: {type: "noul", noul: 0.95}}}
        answers = data.get("answers") if isinstance(data, dict) else None
        return (answers if isinstance(answers, dict) else {}), in_tok, out_tok, cost_usd

    def classify(self, model: str, question: str, text: str, timeout_s: Optional[float] = None) -> DecisionVerdict:
        answers, in_tok, out_tok, cost_usd = self._post(model, {"q1": question}, text, timeout_s)
        if isinstance(answers.get("q1"), dict):
            ans = answers["q1"]
            if isinstance(ans.get("noul"), (int, float)):
                prob = float(ans["noul"])
                return DecisionVerdict(
                    positive=prob >= 0.5,
                    confidence=prob,
                    model=model,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_usd=cost_usd,
                )

        raise RuntimeError("unrecognized System One response shape (expected answers.q1.noul)")

    def classify_many(self, model: str, questions: Sequence[str], text: str, timeout_s: Optional[float] = None) -> ManyVerdict:
        """One request carrying 1 to MAX_MANY_QUESTIONS yes/no questions about the same text; the probabilities come back in the order asked."""
        if not 1 <= len(questions) <= MAX_MANY_QUESTIONS:
            raise ValueError(f"classify_many takes 1 to {MAX_MANY_QUESTIONS} questions (got {len(questions)})")
        keyed = {f"q{i + 1}": q for i, q in enumerate(questions)}
        answers, in_tok, out_tok, cost_usd = self._post(model, keyed, text, timeout_s)
        scores: List[float] = []
        for key in keyed:
            ans = answers.get(key)
            if not (isinstance(ans, dict) and isinstance(ans.get("noul"), (int, float)) and not isinstance(ans.get("noul"), bool)):
                raise RuntimeError(f"unrecognized System One response shape (expected answers.{key}.noul)")
            scores.append(float(ans["noul"]))
        return ManyVerdict(tuple(scores), model, in_tok, out_tok, cost_usd)


class RetryingClassifier:
    """Wrap a classifier: one retry of a TransientError, inside one wall-clock deadline (the shared wrapper of `agent-check stop` and `bench`).

    The deadline ends at `started_at + deadline_s` when `started_at` is given (stop: the clock starts before the key lookup). Without it each
    classify call has its own deadline (bench: per question). One attempt gets min(timeout_s, time left). With little time left nothing is
    tried (`deadline exhausted`), and a failed attempt is retried only when more than RETRY_MIN_REMAINING_S is left. A 4xx, bad JSON and a
    bad shape are never retried. When the tries run out the error is raised: the engine logs `error-let-through` and fails open."""

    def __init__(
        self,
        inner,
        *,
        timeout_s: float,
        deadline_s: float,
        started_at: Optional[float] = None,
        retries: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.inner = inner
        self.timeout_s = timeout_s
        self.deadline_s = deadline_s
        self.started_at = started_at
        self.retries = retries
        self.clock = clock

    def classify(self, model: str, question: str, text: str) -> DecisionVerdict:
        end = (self.started_at if self.started_at is not None else self.clock()) + self.deadline_s
        failures = 0
        while True:
            remaining = end - self.clock()
            if remaining <= ATTEMPT_MIN_REMAINING_S:
                raise RuntimeError("deadline exhausted")
            try:
                return self.inner.classify(model, question, text, timeout_s=min(self.timeout_s, remaining))
            except TransientError:
                failures += 1
                if failures > self.retries or end - self.clock() <= RETRY_MIN_REMAINING_S:
                    raise
