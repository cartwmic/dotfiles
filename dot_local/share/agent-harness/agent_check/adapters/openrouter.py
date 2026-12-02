"""OpenRouter System One decision-model HTTP adapter (Python stdlib only)."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from agent_check.domain.models import DecisionVerdict, validate_model


DEFAULT_API_BASE = "https://openrouter.ai/api/v1/systemone"
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_OP_REF = "op://developer/OpenRouter key - eval-system-one/credential"
INPUT_USD_PER_M = {
    "liquid/d1.3-ultra": 0.042,
    "nace-ai/drex-max": 0.05,
    "baseten/elephant-1": 0.05,
}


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

    def classify(self, model: str, question: str, text: str) -> DecisionVerdict:
        validate_model(model)
        if not self.api_key:
            raise RuntimeError("missing OPENROUTER_API_KEY")

        payload = json.dumps(
            {
                "model": model,
                "state": {"text": text},
                "questions": {
                    "q1": {
                        "type": "bool",
                        "instructions": question,
                        "criteria": {
                            "true": "yes, the condition holds",
                            "false": "no, the condition does not hold",
                        },
                    }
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
        if isinstance(answers, dict) and isinstance(answers.get("q1"), dict):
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
