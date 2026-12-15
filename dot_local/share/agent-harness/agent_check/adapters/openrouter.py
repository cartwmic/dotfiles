"""OpenRouter System One decision-model HTTP adapter (Python stdlib only)."""
from __future__ import annotations

import email.utils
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
from datetime import timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from agent_check.domain.models import DecisionVerdict, ManyVerdict, validate_model
from agent_check.usecases.engine import scrub_secrets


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


class RateLimitError(RuntimeError):
    """An HTTP 429. A plain RuntimeError, never retried and never the fallback. The message is always `openrouter HTTP 429`; `rate_limit` is the
    checked diagnostic (_rate_limit_diagnostic). It reaches only the local stderr line and the private workflow log."""

    def __init__(self, rate_limit: dict) -> None:
        super().__init__("openrouter HTTP 429")
        self.rate_limit = rate_limit


# Fixed lists for the 429 diagnostic: a value not on its list is left out (its field name goes to `omitted`). Adding a name is a reviewed change, made here only.
KNOWN_PROVIDER_NAMES = frozenset(
    {
        "OpenRouter", "openrouter", "Liquid", "LiquidAI", "Liquid AI", "liquid", "Nace", "Nace AI", "NaceAI", "nace-ai", "Baseten", "baseten",
        "OpenAI", "Anthropic", "Google", "Google AI Studio", "Google Vertex", "Amazon Bedrock", "Azure", "Mistral", "Cohere", "xAI", "DeepSeek",
        "Groq", "Cerebras", "SambaNova", "Together", "Fireworks", "DeepInfra", "Lambda", "Hyperbolic", "Novita", "Nebius", "Parasail", "Chutes",
        "Friendli", "Inference.net", "Moonshot AI", "Alibaba", "Z.AI",
    }
)
KNOWN_ERROR_TYPES = frozenset(
    {
        "rate_limit", "rate_limit_exceeded", "rate_limit_error", "too_many_requests", "overloaded", "overloaded_error", "insufficient_quota",
        "quota_exceeded", "capacity_exceeded",
    }
)
KNOWN_LIMIT_SOURCES = frozenset({"openrouter", "upstream", "provider", "key", "user"})

# The name the response gave for the model, logged only when it has the shape of a model slug. The shape cannot hold a URL, a query string or an
# account ID with digits. Checked with fullmatch (not `$`, which would accept a trailing newline).
_MODEL_SLUG = re.compile(r"~?(?:[A-Za-z0-9][A-Za-z0-9-]{0,63}/)?[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?::[a-z0-9][a-z0-9-]{0,31})?")
_LONG_DIGITS = re.compile(r"[0-9]{9,}")
# A run of 12 hex characters also covers a UUID (its last group is 12 hex).
_LONG_HEX = re.compile(r"[0-9A-Fa-f]{12,}")
# A segment (after `~`, `/`, `:`, `.`, `_` or `-`) that starts like an account, key or org name and is followed by a separator or a digit.
_ACCOUNT_SEGMENT = re.compile(r"(?i)(?:^|[~/:._-])(?:acct|account|user|org|key|sk|team|proj|ft)(?:[-_:]|[0-9])")
# Returned in the `_post` slot when the response named a model that `_safe_model_id` withheld. It is never a valid name (a slug has one character at least).
RETURNED_MODEL_OMITTED = ""


def _safe_model_id(value: object) -> Optional[str]:
    """The returned model name when it is safe to log, else None. Checked as given: nothing is stripped or rewritten."""
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        return None
    if _MODEL_SLUG.fullmatch(value) is None or scrub_secrets(value) != value:
        return None
    if _LONG_DIGITS.search(value) or _LONG_HEX.search(value) or _ACCOUNT_SEGMENT.search(value):
        return None
    return value


def _rate_limit_diagnostic(exc: urllib.error.HTTPError) -> dict:
    """The checked diagnostic of an HTTP 429: the status, the recognized names and codes, the rate-limit numbers and Retry-After. Only values that
    pass a check are kept. A present value that does not pass is left out and its field name (never its value) goes to `omitted`. A missing hint is
    left out, and nothing is inferred from its absence. Each part is read on its own: a failure leaves out only that part."""
    diag: dict = {"status": 429}
    omitted: List[str] = []
    meta: dict = {}
    try:
        raw = exc.read(INPUT_LIMIT_BODY_MAX + 1)
        if raw and len(raw) <= INPUT_LIMIT_BODY_MAX:
            outer = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
            head = outer.get("error") if isinstance(outer, dict) else None
            found = head.get("metadata") if isinstance(head, dict) else None
            if isinstance(found, dict):
                meta = found
    except Exception:
        meta = {}

    for key, allowed in (("provider_name", KNOWN_PROVIDER_NAMES), ("error_type", KNOWN_ERROR_TYPES), ("limit_source", KNOWN_LIMIT_SOURCES)):
        val = meta.get(key)
        if val is None:
            continue
        if isinstance(val, str) and val in allowed:
            diag[key] = val
        else:
            omitted.append(key)
    code = meta.get("provider_code")
    if code is not None:
        if type(code) is int and 100 <= code <= 599:
            diag["provider_code"] = code
        else:
            omitted.append("provider_code")

    def header(name: str) -> object:
        """The first value of the named header (case-insensitive): in the response headers, else in error.metadata.headers. No other header is read."""
        sources = [exc.headers]
        if isinstance(meta.get("headers"), dict):
            sources.append(meta["headers"])
        for source in sources:
            try:
                for key, value in source.items():
                    if isinstance(key, str) and key.lower() == name:
                        return value
            except Exception:
                continue
        return None

    def count(value: object) -> Optional[int]:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            n = value
        elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
            n = int(value)
        else:
            return None
        return n if 0 <= n <= 2**53 else None

    for header_name, key in (("x-ratelimit-limit", "ratelimit_limit"), ("x-ratelimit-remaining", "ratelimit_remaining"), ("x-ratelimit-reset", "ratelimit_reset")):
        n = count(header(header_name))
        if n is not None:
            diag[key] = n

    try:
        retry = header("retry-after")
        text = retry.strip() if isinstance(retry, str) and len(retry) <= 64 else ""
        if text and scrub_secrets(text) == text:
            if re.fullmatch(r"[0-9]{1,6}", text) and int(text) <= 86400:
                diag["retry_after_s"] = int(text)
            else:
                when = email.utils.parsedate_to_datetime(text)
                if when.tzinfo is not None and when.utcoffset() is not None:
                    diag["retry_after_utc"] = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass

    if omitted:
        diag["omitted"] = sorted(omitted)
    return diag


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
        if exc.code == 429:
            return RateLimitError(_rate_limit_diagnostic(exc))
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

    def _post(self, model: str, questions: Dict[str, str], text: str, timeout_s: Optional[float]) -> Tuple[dict, int, int, float, Optional[str]]:
        """One System One request with the given questions (key -> instructions). Returns the answers, input and output tokens, the cost in USD, and
        the model name the response gave (None when it gave none, RETURNED_MODEL_OMITTED when the name failed _safe_model_id). Logged only."""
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
        # The model that actually answered, as the response names it. Logged only: it never changes the verdict, a retry or a refusal.
        raw_model = data.get("model") if isinstance(data, dict) else None
        returned_model = (_safe_model_id(raw_model) or RETURNED_MODEL_OMITTED) if isinstance(raw_model, str) and raw_model else None
        return (answers if isinstance(answers, dict) else {}), in_tok, out_tok, cost_usd, returned_model

    def classify(self, model: str, question: str, text: str, timeout_s: Optional[float] = None) -> DecisionVerdict:
        answers, in_tok, out_tok, cost_usd, returned_model = self._post(model, {"q1": question}, text, timeout_s)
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
                    returned_model=returned_model,
                )

        raise RuntimeError("unrecognized System One response shape (expected answers.q1.noul)")

    def classify_many(self, model: str, questions: Sequence[str], text: str, timeout_s: Optional[float] = None) -> ManyVerdict:
        """One request carrying 1 to MAX_MANY_QUESTIONS yes/no questions about the same text; the probabilities come back in the order asked."""
        if not 1 <= len(questions) <= MAX_MANY_QUESTIONS:
            raise ValueError(f"classify_many takes 1 to {MAX_MANY_QUESTIONS} questions (got {len(questions)})")
        keyed = {f"q{i + 1}": q for i, q in enumerate(questions)}
        answers, in_tok, out_tok, cost_usd, _returned_model = self._post(model, keyed, text, timeout_s)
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
