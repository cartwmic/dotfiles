"""Compose the existing decision client and intent route for advisory diff review."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_check.adapters.openrouter import OpenRouterDecisionAdapter
from agent_check.adapters.storage import load_routing_config
from agent_check.domain.models import MODEL_LIMITS, OverLimitError

QUESTION = "Could any hunk violate the owner's numbered intent or exclusions, including unrequested effects?"


def decide(data):
    config = load_routing_config()
    model = config.role("intent").require_active().model
    limits = config.model_limits_map() if config.has_model_limits else MODEL_LIMITS
    if not data:
        return dict(model=model, context_length=limits[model].max_input_tokens, question=QUESTION)
    if data["model"] != model:
        raise ValueError("decision route changed")
    try:
        client = OpenRouterDecisionAdapter(model_limits=limits)
        answer = client.classify(model, QUESTION, data["text"])
        return dict(positive=answer.positive, cost_usd=answer.cost_usd)
    except OverLimitError:
        return dict(abstain="oversized")


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin))))
