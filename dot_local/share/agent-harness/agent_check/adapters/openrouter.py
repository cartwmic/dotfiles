"""OpenRouter System One decision-model HTTP adapter (Python stdlib only)."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from agent_check.domain.models import DecisionVerdict, validate_model


DEFAULT_API_BASE = "https://openrouter.ai/api/v1/systemone"
DEFAULT_TIMEOUT_S = 5.0


class OpenRouterDecisionAdapter:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")
        self.api_base = (api_base or os.environ.get("OPENROUTER_API_BASE") or DEFAULT_API_BASE).rstrip("/")
        self.timeout_s = timeout_s

    def classify(self, model: str, question: str, text: str) -> DecisionVerdict:
        validate_model(model)
        if not self.api_key:
            raise RuntimeError("missing OPENROUTER_API_KEY")

        payload = json.dumps(
            {
                "model": model,
                "input": text,
                "questions": [{"id": "q1", "type": "boolean", "question": question}],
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
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"openrouter HTTP {exc.code}") from exc
        except Exception as exc:
            raise RuntimeError(f"openrouter request failed: {exc}") from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("openrouter returned invalid JSON") from exc

        # Accept either {answers: [{answer: bool, confidence: float}]} or {positive: bool, confidence: float}
        if isinstance(data, dict) and isinstance(data.get("answers"), list) and data["answers"]:
            first = data["answers"][0]
            if not isinstance(first, dict) or not isinstance(first.get("answer"), bool):
                raise RuntimeError("malformed decision answer payload")
            conf = float(first.get("confidence", 1.0))
            return DecisionVerdict(positive=first["answer"], confidence=conf, model=model)

        if isinstance(data, dict) and isinstance(data.get("positive"), bool):
            conf = float(data.get("confidence", 1.0))
            return DecisionVerdict(positive=data["positive"], confidence=conf, model=model)

        raise RuntimeError("unrecognized decision-model response shape")
