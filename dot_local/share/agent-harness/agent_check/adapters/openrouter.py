"""OpenRouter System One decision-model HTTP adapter (Python stdlib only)."""
from __future__ import annotations

import email.utils
import http.client
import json
import math
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple, TypeVar, Union

from agent_check.domain.models import (
    MODEL_LIMITS,
    DecisionVerdict,
    ManyVerdict,
    ModelLimits,
    OverLimitError,
    QuestionSpec,
    check_request_limits,
    validate_model,
)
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
TESTS_OP_REF = "op://developer/OpenRouter key - tests/credential"
DEFAULT_OP_REF = "op://developer/OpenRouter key - eval-system-one/credential"
INPUT_USD_PER_M = {
    "liquid/d1.3-ultra-20261130": 0.042,
    "nace-ai/drex-max-20261016": 0.05,
    "nace-ai/drex-max-v2-20261214": 0.06,
    "baseten/elephant-1-20261021": 0.05,
}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TEST_KEY_PREFIXES = ("sk-or-v1-test-", "test-")


class TransientError(RuntimeError):
    """A failure that a second try can fix: a read or connect timeout, a dropped connection, a TLS fault or an HTTP 5xx.

    It is a RuntimeError, so every caller that catches RuntimeError still does. A 4xx, bad JSON and a bad response shape are plain RuntimeErrors."""


class ResponseValidationError(RuntimeError):
    """Permanent error raised on missing/mismatched model identity, malformed answers, bad scores, or rejected redirects."""

    def __init__(
        self,
        message: str,
        *,
        returned_model: Optional[str] = None,
        returned_model_omitted: bool = False,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.returned_model = returned_model
        self.returned_model_omitted = returned_model_omitted
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP redirects rather than following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise ResponseValidationError(f"openrouter HTTP {code} redirect rejected")


# Transient by exception TYPE (isinstance, never the message): a timeout, any connection error (reset, refused, aborted, remote disconnect),
# a TLS fault, or an HTTP protocol fault while reading the body (IncompleteRead, BadStatusLine).
_TRANSIENT_TYPES = (TimeoutError, socket.timeout, ConnectionError, ssl.SSLError, http.client.HTTPException)

# Error bodies are read only up to this many bytes.
ERROR_BODY_MAX = 4096


class RateLimitError(RuntimeError):
    """An HTTP 429. Only stop checks can retry a temporary rate limit. The message is always `openrouter HTTP 429`; `rate_limit` is the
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


def is_test_api_key(key: str) -> bool:
    """True only for explicitly designated fake/test API keys."""
    return isinstance(key, str) and any(key.startswith(p) and len(key) > len(p) for p in _TEST_KEY_PREFIXES)


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment or parsed.path != "/api/v1/systemone":
        return False
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    return port is not None and 1 <= port <= 65535


def validate_api_base(api_base: str, *, allow_loopback: Optional[bool] = None) -> str:
    """Pin System One endpoint to exact https://openrouter.ai/api/v1/systemone (or loopback in explicit test mode)."""
    if not isinstance(api_base, str) or not api_base or any(ch.isspace() for ch in api_base):
        raise ValueError("unapproved System One endpoint")
    normalized = api_base.rstrip("/")
    if normalized == DEFAULT_API_BASE:
        return normalized
    loopback_enabled = (os.environ.get("AGENT_CHECK_ALLOW_TEST_LOOPBACK") == "1") if allow_loopback is None else bool(allow_loopback)
    if loopback_enabled and _is_loopback_url(normalized):
        return normalized
    raise ValueError(f"unapproved System One endpoint; only {DEFAULT_API_BASE} is allowed")


def _error_metadata(exc: urllib.error.HTTPError) -> dict:
    try:
        raw = exc.read(ERROR_BODY_MAX + 1)
        if raw and len(raw) <= ERROR_BODY_MAX:
            outer = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
            head = outer.get("error") if isinstance(outer, dict) else None
            found = head.get("metadata") if isinstance(head, dict) else None
            if isinstance(found, dict):
                return found
    except Exception:
        pass
    return {}


def _rate_limit_diagnostic(exc: urllib.error.HTTPError) -> dict:
    """The checked diagnostic of an HTTP 429: the status, the recognized names and codes, the rate-limit numbers and Retry-After. Only values that
    pass a check are kept. A present value that does not pass is left out and its field name (never its value) goes to `omitted`. A missing hint is
    left out, and nothing is inferred from its absence. Each part is read on its own: a failure leaves out only that part."""
    diag: dict = {"status": 429}
    omitted: List[str] = []
    meta = _error_metadata(exc)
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

    if header("retry-after") is not None and not ("retry_after_s" in diag or "retry_after_utc" in diag):
        omitted.append("retry_after")
    if omitted:
        diag["omitted"] = sorted(omitted)
    return diag


def _no_duplicate_keys(pairs: List[Tuple[str, object]]) -> dict:
    """object_pairs_hook: a JSON object that repeats a key is malformed, so the whole body is refused."""
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate JSON key")
    return dict(pairs)


def classify_error(exc: BaseException) -> RuntimeError:
    """Turn what urllib raised into a TransientError or a plain RuntimeError (the caller raises it `from exc`).

    HTTPError subclasses URLError, so it is sorted first: a 5xx is transient and a 429 carries its own retry hints."""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 429:
            return RateLimitError(_rate_limit_diagnostic(exc))
        msg = f"openrouter HTTP {exc.code}"
        if exc.code in (402, 403):
            source = _error_metadata(exc).get("limit_source")
            if source in ("openrouter_key_limit", "openrouter_credits"):
                msg += f" {source}"
        return TransientError(msg) if exc.code >= 500 else RuntimeError(msg)
    msg = f"openrouter request failed: {exc}"
    if isinstance(exc, urllib.error.URLError):
        return TransientError(msg) if isinstance(exc.reason, _TRANSIENT_TYPES) else RuntimeError(msg)
    if isinstance(exc, _TRANSIENT_TYPES):
        return TransientError(msg)
    return RuntimeError(msg)


def _resolve_api_key(*, is_loopback: bool = False, experiment: bool = False) -> str:
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    ref = os.environ.get("AGENT_CHECK_OP_REF", TESTS_OP_REF if experiment else DEFAULT_OP_REF)
    if experiment and not is_loopback and (env_key or ref != TESTS_OP_REF):
        raise ValueError("Experiments require the tests key from 1Password; unset OPENROUTER_API_KEY and AGENT_CHECK_OP_REF.")
    if env_key:
        return env_key
    if os.environ.get("AGENT_CHECK_DISABLE_OP") == "1":
        return ""
    explicit_helper = os.environ.get("AGENT_CHECK_OP_HELPER")
    if is_loopback and not explicit_helper:
        return ""
    helper = Path(
        explicit_helper or str(Path.home() / ".local/user_scripts/op_read_cached.sh")
    )
    if not helper.is_file() or not os.access(helper, os.X_OK):
        return ""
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


def _safe_nonneg_int(val: object) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    num = float(val)
    if not math.isfinite(num) or num < 0:
        return 0
    return int(num)


_T = TypeVar("_T")


class OpenRouterDecisionAdapter:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        experiment: bool = False,
        api_base: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        allow_loopback: Optional[bool] = None,
        model_limits: Optional[Dict[str, ModelLimits]] = None,
        transport: Optional[Callable[[urllib.request.Request, float], bytes]] = None,
        key_lookup: Optional[Callable[[bool], str]] = None,
    ) -> None:
        raw_base = api_base if api_base is not None else (os.environ.get("OPENROUTER_API_BASE") or DEFAULT_API_BASE)
        self.api_base = raw_base.rstrip("/")
        self._allow_loopback = allow_loopback
        self.timeout_s = timeout_s
        self.last_attempts = 0
        self._opener: Optional[urllib.request.OpenerDirector] = None
        self._transport = transport
        self._model_limits = dict(model_limits) if model_limits is not None else dict(MODEL_LIMITS)
        if experiment and api_key is not None:
            raise ValueError("Experiments require the tests key from 1Password.")
        if api_key is None:
            validated = validate_api_base(self.api_base, allow_loopback=self._allow_loopback)
            loopback = _is_loopback_url(validated)
            resolved = key_lookup(loopback) if key_lookup is not None else _resolve_api_key(is_loopback=loopback, experiment=experiment)
            if loopback and resolved and not is_test_api_key(resolved):
                raise ValueError("loopback endpoint requires a test API key")
            self.api_key = resolved
        else:
            self.api_key = api_key

    def _limits_for(self, model: str) -> ModelLimits:
        limits = self._model_limits.get(model)
        if limits is None:
            raise ValueError(f"missing configured model limits for {model!r}")
        return limits

    def _post(
        self,
        model: str,
        questions: Dict[str, QuestionSpec],
        text: str,
        timeout_s: Optional[float],
    ) -> Tuple[Dict[str, float], int, int, float, Optional[str]]:
        """One System One request with strict preflight, endpoint, credential, redirect, model identity, and score validation."""
        self.last_attempts = 0
        validate_model(model)
        limits = self._limits_for(model)
        endpoint = validate_api_base(self.api_base, allow_loopback=self._allow_loopback)

        payload = json.dumps(
            {
                "model": model,
                "state": {"text": text},
                "questions": {
                    key: {
                        "type": "noul",
                        "instructions": spec.instructions,
                        "criteria": {
                            "true": spec.criteria_true,
                            "false": spec.criteria_false,
                        },
                    }
                    for key, spec in questions.items()
                },
            }
        ).encode("utf-8")

        check_request_limits(
            model=model,
            text=text,
            questions=list(questions.values()),
            payload_bytes=len(payload),
            limits=limits,
        )

        if not self.api_key:
            raise RuntimeError("missing OPENROUTER_API_KEY")
        if _is_loopback_url(endpoint) and not is_test_api_key(self.api_key):
            raise ValueError("loopback endpoint requires a test API key")

        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        effective_timeout = self.timeout_s if timeout_s is None else timeout_s
        self.last_attempts = 1
        try:
            if self._transport is not None:
                raw = self._transport(req, effective_timeout).decode("utf-8")
            else:
                if self._opener is None:
                    # One per adapter: build_opener loads the CA certificates (about 60 ms of CPU), and `bench` sends one request per gold row.
                    self._opener = urllib.request.build_opener(_NoRedirectHandler())
                with self._opener.open(req, timeout=effective_timeout) as resp:
                    raw = resp.read().decode("utf-8")
        except ResponseValidationError:
            raise
        except Exception as exc:
            raise classify_error(exc) from exc

        try:
            data = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ResponseValidationError("openrouter returned invalid JSON") from exc

        if not isinstance(data, dict):
            raise ResponseValidationError("openrouter response must be a JSON object")

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        in_tok = _safe_nonneg_int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        out_tok = _safe_nonneg_int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        raw_cost = usage.get("cost")
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and math.isfinite(float(raw_cost)) and float(raw_cost) >= 0.0:
            cost_usd = float(raw_cost)
        else:
            cost_usd = round((in_tok / 1_000_000.0) * INPUT_USD_PER_M.get(model, 0.05), 8)

        raw_model = data.get("model")
        if isinstance(raw_model, str) and raw_model:
            safe_model = _safe_model_id(raw_model)
            returned_model: Optional[str] = safe_model if safe_model is not None else RETURNED_MODEL_OMITTED
            returned_omitted = safe_model is None
        else:
            returned_model = None
            returned_omitted = False

        def fail(message: str) -> ResponseValidationError:
            return ResponseValidationError(
                message,
                returned_model=returned_model,
                returned_model_omitted=returned_omitted,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=cost_usd,
            )

        if not isinstance(raw_model, str) or not raw_model:
            raise fail("missing model identity in System One response")
        if raw_model != model:
            shown = returned_model if returned_model else "[omitted]"
            raise fail(f"model identity mismatch: requested {model!r}, returned {shown!r}")

        answers = data.get("answers")
        if not isinstance(answers, dict):
            raise fail("unrecognized System One response shape (expected answers object)")
        expected_keys = set(questions.keys())
        actual_keys = set(answers.keys())
        if actual_keys != expected_keys:
            missing = sorted(expected_keys - actual_keys)
            extra = len(actual_keys - expected_keys)
            raise fail(f"answer key mismatch (missing={missing}, extra={extra})")

        parsed: Dict[str, float] = {}
        for key in questions:
            ans = answers[key]
            if not isinstance(ans, dict):
                raise fail(f"unrecognized System One response shape (expected answers.{key} object)")
            raw_noul = ans.get("noul")
            if isinstance(raw_noul, bool) or not isinstance(raw_noul, (int, float)):
                raise fail(f"invalid noul score for {key}: expected number")
            if not 0.0 <= raw_noul <= 1.0:
                raise fail(f"out-of-range noul score for {key}")
            parsed[key] = float(raw_noul)

        return parsed, in_tok, out_tok, cost_usd, returned_model

    def classify(
        self,
        model: str,
        question: Union[str, QuestionSpec],
        text: str,
        timeout_s: Optional[float] = None,
    ) -> DecisionVerdict:
        spec = question if isinstance(question, QuestionSpec) else QuestionSpec("q1", question)
        parsed, in_tok, out_tok, cost_usd, returned_model = self._post(model, {spec.id: spec}, text, timeout_s)
        prob = parsed[spec.id]
        return DecisionVerdict(
            positive=prob >= 0.5,
            confidence=prob,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            returned_model=returned_model,
        )

    def classify_many(
        self,
        model: str,
        questions: Sequence[Union[str, QuestionSpec]],
        text: str,
        timeout_s: Optional[float] = None,
    ) -> ManyVerdict:
        """One request carrying 1 to MAX_MANY_QUESTIONS yes/no questions about the same text; answers are keyed by question ID."""
        self.last_attempts = 0
        if not 1 <= len(questions) <= MAX_MANY_QUESTIONS:
            raise ValueError(f"classify_many takes 1 to {MAX_MANY_QUESTIONS} questions (got {len(questions)})")
        keyed: Dict[str, QuestionSpec] = {}
        for i, q in enumerate(questions):
            spec = q if isinstance(q, QuestionSpec) else QuestionSpec(id=f"q{i + 1}", instructions=q)
            if spec.id in keyed:
                raise ValueError(f"duplicate question id {spec.id!r}")
            keyed[spec.id] = spec
        parsed, in_tok, out_tok, cost_usd, returned_model = self._post(model, keyed, text, timeout_s)
        ordered_answers = tuple((qid, parsed[qid]) for qid in keyed)
        scores = tuple(score for _, score in ordered_answers)
        return ManyVerdict(
            scores=scores,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            answers=ordered_answers,
            returned_model=returned_model,
        )


class RetryingClassifier:
    """Wrap a classifier: one retry of a TransientError, inside one wall-clock deadline (the shared wrapper of `agent-check stop` and `bench`).

    The deadline ends at `started_at + deadline_s` when `started_at` is given (stop: the clock starts before the key lookup). Without it each
    classify call has its own deadline (bench: per question). One attempt gets min(timeout_s, time left). With little time left nothing is
    tried (`deadline exhausted`), and a failed attempt is retried only when more than RETRY_MIN_REMAINING_S is left. Only stop checks retry temporary 429s. Other 4xx errors and
    malformed responses are final. When the tries run out the error is raised: the engine logs `error-let-through` and fails open."""

    def __init__(
        self,
        inner,
        *,
        timeout_s: float,
        deadline_s: float,
        started_at: Optional[float] = None,
        retries: int = 1,
        retry_rate_limits: bool = False,
        clock: Callable[[], float] = time.monotonic,
        wall_time: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.inner = inner
        self.timeout_s = timeout_s
        self.deadline_s = deadline_s
        self.started_at = started_at
        self.retries = retries
        self.retry_rate_limits = retry_rate_limits
        self.clock = clock
        self.wall_time = wall_time
        self.sleep = sleep
        self.last_attempts = 0
        self.last_retries = 0

    def _run_with_retry(self, call: Callable[[float], _T]) -> _T:
        end = (self.started_at if self.started_at is not None else self.clock()) + self.deadline_s
        self.last_attempts = 0
        self.last_retries = 0
        while True:
            remaining = end - self.clock()
            if remaining <= ATTEMPT_MIN_REMAINING_S:
                raise RuntimeError("deadline exhausted")
            try:
                return call(min(self.timeout_s, remaining))
            except (TransientError, RateLimitError) as exc:
                if self.last_retries >= self.retries:
                    raise
                wait = 0
                if isinstance(exc, RateLimitError):
                    info = exc.rate_limit
                    if (not self.retry_rate_limits or info.get("limit_source") == "key"
                            or info.get("error_type") in ("insufficient_quota", "quota_exceeded")
                            or info.get("provider_code") in (401, 402, 403)
                            or set(info.get("omitted", ())) & {"limit_source", "error_type", "retry_after"}):
                        raise
                    wait = info.get("retry_after_s", 0)
                    if "retry_after_utc" in info:
                        wait = max(0, datetime.fromisoformat(info["retry_after_utc"]).timestamp() - self.wall_time())
                if end - self.clock() - wait <= RETRY_MIN_REMAINING_S:
                    raise
                if wait:
                    self.sleep(wait)
                self.last_retries += 1
            finally:
                self.last_attempts += getattr(self.inner, "last_attempts", 1)

    def classify(self, model: str, question: Union[str, QuestionSpec], text: str) -> DecisionVerdict:
        return self._run_with_retry(lambda timeout_s: self.inner.classify(model, question, text, timeout_s=timeout_s))

    def classify_many(
        self,
        model: str,
        questions: Sequence[Union[str, QuestionSpec]],
        text: str,
    ) -> ManyVerdict:
        return self._run_with_retry(lambda timeout_s: self.inner.classify_many(model, questions, text, timeout_s=timeout_s))
