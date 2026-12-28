#!/usr/bin/env python3
"""Unit tests for the retry wrapper and the error classifier in agent_check/adapters/openrouter.py (used by cli.py for `stop` and `bench`).

The black-box tests in test_agent_check.py run the real CLI against a stub server; these run the pieces directly with a fake clock, so the
arithmetic (one retry, 0.5 s floor, per-attempt clamp) is checked exactly and without sleeping."""
from __future__ import annotations

import http.client
import io
import socket
import ssl
import sys
import unittest
from unittest.mock import patch
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "dot_local/share/agent-harness"))

from agent_check.adapters.openrouter import (  # noqa: E402
    RateLimitError,
    ResponseValidationError,
    RetryingClassifier,
    TransientError,
    classify_error,
)
from agent_check.domain.models import DecisionVerdict, ManyVerdict, QuestionSpec  # noqa: E402


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeInner:
    """Plays a list of results; each call costs `cost` seconds of fake time. Records the timeout each attempt was given."""

    def __init__(self, clock, script, cost=0.0):
        self.clock, self.script, self.cost, self.timeouts = clock, list(script), cost, []

    def classify(self, model, question, text, timeout_s=None):
        self.timeouts.append(timeout_s)
        self.clock.now += self.cost
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def classify_many(self, model, questions, text, timeout_s=None):
        self.timeouts.append(timeout_s)
        self.clock.now += self.cost
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


OK = DecisionVerdict(positive=False, confidence=0.04, model="liquid/d1.3-ultra-20261130")
OK_MANY = ManyVerdict(
    scores=(0.04, 0.05),
    model="liquid/d1.3-ultra-20261130",
    answers=(("a", 0.04), ("b", 0.05)),
)


class ClassifyErrorTests(unittest.TestCase):
    def test_http_5xx_is_transient_and_every_4xx_is_final(self):
        self.assertIsInstance(classify_error(urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(b""))), TransientError)
        self.assertIsInstance(classify_error(urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b""))), TransientError)
        for code in (400, 401, 404, 429):
            err = classify_error(urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b"")))
            self.assertNotIsInstance(err, TransientError, code)
            self.assertEqual(str(err), f"openrouter HTTP {code}")

    def test_url_error_reasons_are_sorted_by_isinstance_not_exact_type(self):
        for reason in (
            socket.timeout("t"),
            TimeoutError("t"),
            ConnectionResetError(104, "reset"),  # a subclass of ConnectionError: an exact-type check would miss it
            ConnectionRefusedError(111, "refused"),
            BrokenPipeError(32, "pipe"),
            ssl.SSLError(1, "tls"),
            ssl.SSLCertVerificationError(1, "cert"),  # a subclass of ssl.SSLError
            http.client.RemoteDisconnected("gone"),
        ):
            self.assertIsInstance(classify_error(urllib.error.URLError(reason)), TransientError, repr(reason))
        for reason in ("unknown url type", OSError(2, "no such file"), PermissionError(13, "denied")):
            self.assertNotIsInstance(classify_error(urllib.error.URLError(reason)), TransientError, repr(reason))

    def test_bare_errors_from_a_body_read_are_transient(self):
        for exc in (
            socket.timeout("read timed out"),
            ConnectionResetError(104, "reset"),
            ssl.SSLError(1, "tls"),
            http.client.IncompleteRead(b"abc", 500),
            http.client.BadStatusLine("x"),
        ):
            self.assertIsInstance(classify_error(exc), TransientError, repr(exc))
        self.assertNotIsInstance(classify_error(ValueError("nope")), TransientError)
        self.assertNotIsInstance(classify_error(OSError(2, "no such file")), TransientError)


class RetryingClassifierTests(unittest.TestCase):
    def make(self, script, *, cost=0.0, timeout_s=8.0, deadline_s=20.0, started_ago=0.0, with_started=True):
        clock = FakeClock()
        inner = FakeInner(clock, script, cost)
        started = clock.now - started_ago if with_started else None
        return RetryingClassifier(inner, timeout_s=timeout_s, deadline_s=deadline_s, started_at=started, clock=clock), inner, clock

    def test_stop_respects_retry_after_and_the_remaining_budget(self):
        for hint in ("2", "Thu, 01 Jan 1970 00:01:42 GMT"):
            with self.subTest(hint=hint):
                error = classify_error(urllib.error.HTTPError("u", 429, "busy", {"Retry-After": hint}, io.BytesIO()))
                rc, inner, clock = self.make([error, OK_MANY], deadline_s=3)
                rc.retry_rate_limits = True
                with patch("time.time", return_value=100), patch("time.sleep", side_effect=lambda s: setattr(clock, "now", clock.now + s)):
                    self.assertIs(rc.classify_many("m", [], "t"), OK_MANY)
                self.assertEqual(inner.timeouts, [3, 1])
                self.assertEqual((rc.last_attempts, rc.last_retries), (2, 1))

    def test_stop_does_not_retry_quota_key_or_unaffordable_wait(self):
        for info in ({"limit_source": "key"}, {"error_type": "insufficient_quota"}, {"error_type": "quota_exceeded"},
                     {"provider_code": 401}, {"retry_after_s": 20}, {"omitted": ["retry_after"]}):
            with self.subTest(info=info):
                rc, inner, _ = self.make([RateLimitError(info), OK])
                rc.retry_rate_limits = True
                with self.assertRaises(RateLimitError):
                    rc.classify("m", "q", "t")
                self.assertEqual(len(inner.timeouts), 1)

    def test_stop_shares_one_retry_across_busy_and_network_errors(self):
        for last in (TransientError("timeout"), RateLimitError({"status": 429})):
            rc, inner, _ = self.make([RateLimitError({"status": 429}), last, OK])
            rc.retry_rate_limits = True
            with self.assertRaises(type(last)):
                rc.classify("m", "q", "t")
            self.assertEqual((rc.last_attempts, rc.last_retries), (2, 1))

    def test_a_transient_failure_is_retried_once_and_the_second_answer_returns(self):
        rc, inner, _ = self.make([TransientError("t"), OK])
        self.assertIs(rc.classify("m", "q", "t"), OK)
        self.assertEqual(len(inner.timeouts), 2)

    def test_only_one_retry(self):
        rc, inner, _ = self.make([TransientError("a"), TransientError("b"), OK])
        with self.assertRaises(TransientError) as cm:
            rc.classify("m", "q", "t")
        self.assertEqual(str(cm.exception), "b")
        self.assertEqual(len(inner.timeouts), 2)

    def test_a_plain_error_is_never_retried(self):
        rc, inner, _ = self.make([RuntimeError("openrouter HTTP 400"), OK])
        with self.assertRaises(RuntimeError):
            rc.classify("m", "q", "t")
        self.assertEqual(len(inner.timeouts), 1)

    def test_each_attempt_gets_the_smaller_of_the_timeout_and_the_time_left(self):
        rc, inner, _ = self.make([OK], started_ago=15.0)  # 5 s left of 20
        rc.classify("m", "q", "t")
        self.assertEqual(inner.timeouts, [5.0])
        rc, inner, _ = self.make([OK], started_ago=1.0)
        rc.classify("m", "q", "t")
        self.assertEqual(inner.timeouts, [8.0])

    def test_no_attempt_when_the_deadline_is_spent(self):
        rc, inner, _ = self.make([OK], started_ago=19.96)  # 0.04 s left: under the 0.05 floor
        with self.assertRaisesRegex(RuntimeError, "deadline exhausted"):
            rc.classify("m", "q", "t")
        self.assertEqual(inner.timeouts, [])

    def test_no_retry_when_half_a_second_or_less_is_left(self):
        rc, inner, _ = self.make([TransientError("t"), OK], cost=0.6, started_ago=18.9)  # attempt ends with 0.5 s left
        with self.assertRaises(TransientError):
            rc.classify("m", "q", "t")
        self.assertEqual(len(inner.timeouts), 1)
        rc, inner, _ = self.make([TransientError("t"), OK], cost=0.5, started_ago=18.8)  # attempt ends with 0.7 s left
        self.assertIs(rc.classify("m", "q", "t"), OK)
        self.assertEqual(len(inner.timeouts), 2)
        self.assertAlmostEqual(inner.timeouts[1], 0.7, places=6)

    def test_without_started_at_every_call_has_its_own_deadline(self):
        rc, inner, clock = self.make([OK, OK], cost=15.0, with_started=False)
        rc.classify("m", "q", "t")
        rc.classify("m", "q", "t")  # a shared clock would have 5 s left here; its own has 20
        self.assertEqual(inner.timeouts, [8.0, 8.0])

    def test_classify_many_retries_transient_once_and_tracks_last_attempts_and_retries(self):
        qs = [QuestionSpec("a", "first"), QuestionSpec("b", "second")]
        rc, inner, _ = self.make([OK_MANY])
        self.assertIs(rc.classify_many("m", qs, "t"), OK_MANY)
        self.assertEqual((rc.last_attempts, rc.last_retries, len(inner.timeouts)), (1, 0, 1))

        rc, inner, _ = self.make([TransientError("503"), OK_MANY], cost=0.5, started_ago=18.8)
        self.assertIs(rc.classify_many("m", qs, "t"), OK_MANY)
        self.assertEqual((rc.last_attempts, rc.last_retries, len(inner.timeouts)), (2, 1, 2))
        self.assertAlmostEqual(inner.timeouts[1], 0.7, places=6)

        rc, inner, _ = self.make([TransientError("a"), TransientError("b"), OK_MANY])
        with self.assertRaises(TransientError):
            rc.classify_many("m", qs, "t")
        self.assertEqual((rc.last_attempts, rc.last_retries, len(inner.timeouts)), (2, 1, 2))

    def test_classify_many_never_retries_permanent_errors_or_runs_past_deadline(self):
        qs = [QuestionSpec("a", "first"), QuestionSpec("b", "second")]
        for err in (
            ResponseValidationError("bad shape"),
            RateLimitError({"status": 429}),
            RuntimeError("openrouter HTTP 400"),
            ValueError("bad"),
        ):
            with self.subTest(err=type(err).__name__):
                rc, inner, _ = self.make([err, OK_MANY])
                with self.assertRaises(type(err)):
                    rc.classify_many("m", qs, "t")
                self.assertEqual((rc.last_attempts, rc.last_retries, len(inner.timeouts)), (1, 0, 1))

        rc, inner, _ = self.make([OK_MANY], started_ago=19.96)
        with self.assertRaisesRegex(RuntimeError, "deadline exhausted"):
            rc.classify_many("m", qs, "t")
        self.assertEqual((rc.last_attempts, rc.last_retries, inner.timeouts), (0, 0, []))

        rc, inner, _ = self.make([TransientError("t"), OK_MANY], cost=0.6, started_ago=18.9)
        with self.assertRaises(TransientError):
            rc.classify_many("m", qs, "t")
        self.assertEqual((rc.last_attempts, rc.last_retries, len(inner.timeouts)), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
