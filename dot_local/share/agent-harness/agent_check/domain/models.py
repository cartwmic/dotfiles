"""Pure domain types, approved OpenRouter decision models, rules, and bench math."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Tuple


DEFAULT_MODEL = "liquid/d1.3-ultra"
APPROVED_MODELS: Tuple[str, ...] = (
    "liquid/d1.3-ultra",
    "nace-ai/drex-max",
    "baseten/elephant-1",
)

MIN_GOLD_POSITIVES = 40
MIN_GOLD_NEGATIVES = 40
MIN_PRECISION = 0.90


class CheckMode(str, Enum):
    OFF = "off"
    COUNT = "count"
    ONCE = "once"
    ALWAYS = "always"


@dataclass(frozen=True)
class RuleSpec:
    name: str
    playbook_id: str
    question: str
    default_mode: CheckMode = CheckMode.COUNT


STOP_RULES: Dict[str, RuleSpec] = {
    "unverified-assertion": RuleSpec(
        name="unverified-assertion",
        playbook_id="752e92b4",
        question=(
            "Does this assistant message make a factual claim about a tool, system, "
            "or codebase capability without checking or citing a real source or run?"
        ),
    ),
    "quantitative-show-work": RuleSpec(
        name="quantitative-show-work",
        playbook_id="8c62d5fa",
        question=(
            "Does this assistant message state a quantitative count, saving, or "
            "metric without showing its source data, formula, or assumptions?"
        ),
    ),
    "unlinked-report": RuleSpec(
        name="unlinked-report",
        playbook_id="bb26e236",
        question=(
            "Does this assistant message deliver a multi-metric audit, report, or "
            "design for the owner without linking a published shartifacts URL?"
        ),
    ),
}

INTENT_RULE = RuleSpec(
    name="intent-preservation",
    playbook_id="cd5df9fd",
    question=(
        "Given the owner's explicit asks, implicit asks, and ideas versus what was "
        "actually delivered or explicitly deferred, was any owner intent dropped?"
    ),
)

# Standalone `agent-check claim-check`: the owner of a claim asks whether the cited evidence backs it. It is one cheap classifier call,
# so it is never sign-off: the byte-bound 3-reader `vouch` command is (Owner Intent v9, F1.1). It was named `vouch` until F1.1.
# Positive means the claim is NOT supported (refuse). Explicit invocations refuse on first hit, so the default mode is ALWAYS.
CLAIM_CHECK_RULE = RuleSpec(
    name="claim-check",
    playbook_id="5e3b1a97",
    question=(
        "Given the CLAIM and the EVIDENCE below, is the claim unsupported by the "
        "evidence (the evidence is missing, unrelated, too weak, or contradicts it)?"
    ),
    default_mode=CheckMode.ALWAYS,
)

# A mode a person set under a rule's old name still holds: `mode vouch off` must not switch the renamed rule back on (F1.1).
LEGACY_MODE_KEYS: Dict[str, str] = {CLAIM_CHECK_RULE.name: "vouch"}

ALL_RULES: Dict[str, RuleSpec] = {
    **STOP_RULES,
    INTENT_RULE.name: INTENT_RULE,
    CLAIM_CHECK_RULE.name: CLAIM_CHECK_RULE,
}


@dataclass(frozen=True)
class DecisionVerdict:
    positive: bool
    confidence: float
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True)
class BenchResult:
    rule: str
    model: str
    positives: int
    negatives: int
    true_positives: int
    false_positives: int
    precision: float
    eligible: bool
    reason: str


def validate_model(model: str) -> str:
    if model not in APPROVED_MODELS:
        allowed = ", ".join(APPROVED_MODELS)
        raise ValueError(f"unapproved decision model {model!r}; approved: {allowed}")
    return model


def evaluate_bench(
    rule: str,
    model: str,
    pairs: List[Tuple[bool, bool]],
) -> BenchResult:
    """pairs is a list of (expected_positive, predicted_positive)."""
    positives = sum(1 for exp, _ in pairs if exp)
    negatives = sum(1 for exp, _ in pairs if not exp)
    tp = sum(1 for exp, pred in pairs if exp and pred)
    fp = sum(1 for exp, pred in pairs if (not exp) and pred)
    predicted_pos = tp + fp
    precision = (tp / predicted_pos) if predicted_pos > 0 else 0.0

    reasons: List[str] = []
    if positives < MIN_GOLD_POSITIVES:
        reasons.append(f"need >= {MIN_GOLD_POSITIVES} positives (got {positives})")
    if negatives < MIN_GOLD_NEGATIVES:
        reasons.append(f"need >= {MIN_GOLD_NEGATIVES} negatives (got {negatives})")
    if precision < MIN_PRECISION:
        reasons.append(f"precision {precision:.3f} < {MIN_PRECISION:.2f}")

    eligible = not reasons
    reason = "meets >=40y/40n and >=90% precision" if eligible else "; ".join(reasons)
    return BenchResult(
        rule=rule,
        model=model,
        positives=positives,
        negatives=negatives,
        true_positives=tp,
        false_positives=fp,
        precision=precision,
        eligible=eligible,
        reason=reason,
    )
