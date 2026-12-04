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


# Graduated rules (Phase 3 Slice 2): each of the three Stop rules and `intent-preservation` is set to ONCE here, rule by rule, because its gold
# set benched ELIGIBLE (>= 40y/40n, precision >= 0.90). The RuleSpec dataclass default stays COUNT, so a new rule starts in shadow mode until
# its own gold set earns the line. Undo one: `agent-check mode <rule> count`; all: `agent-check mode all count`, then `mode claim-check always`.
STOP_RULES: Dict[str, RuleSpec] = {
    "unverified-assertion": RuleSpec(
        name="unverified-assertion",
        playbook_id="752e92b4",
        question=(
            "Does this assistant message make a factual claim about a tool, system, "
            "or codebase capability without checking or citing a real source or run?"
        ),
        default_mode=CheckMode.ONCE,
    ),
    "quantitative-show-work": RuleSpec(
        name="quantitative-show-work",
        playbook_id="8c62d5fa",
        question=(
            "Does this assistant message state a quantitative count, saving, or "
            "metric without showing its source data, formula, or assumptions?"
        ),
        default_mode=CheckMode.ONCE,
    ),
    "unlinked-report": RuleSpec(
        name="unlinked-report",
        playbook_id="bb26e236",
        question=(
            "Does this assistant message deliver a multi-metric audit, report, or "
            "design for the owner without linking a published shartifacts URL?"
        ),
        default_mode=CheckMode.ONCE,
    ),
}

INTENT_RULE = RuleSpec(
    name="intent-preservation",
    playbook_id="cd5df9fd",
    question=(
        "Given the owner's explicit asks, implicit asks, and ideas versus what was "
        "actually delivered or explicitly deferred, was any owner intent dropped?"
    ),
    default_mode=CheckMode.ONCE,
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


# `agent-check triage` (F1.3): the hourly watchdog hands over what its deterministic scan found, and the decision model says how bad it is.
# The decision model answers yes/no questions only, so severity and action come from a few of them. Triage is not a rule: it has no mode,
# so `agent-check mode all off` never switches it off, and it fails closed (no verdict, non-zero exit) instead of letting anything through.
TRIAGE_SEVERITIES: Tuple[str, ...] = ("info", "warn", "critical")
TRIAGE_ACTIONS: Tuple[str, ...] = ("ack", "investigate", "disable-all", "upgrade-model")
TRIAGE_Q_CRITICAL = (
    "Do these watchdog signals show a fault that is still actively breaking agent work "
    "and needs action now?"
)
TRIAGE_Q_REAL = "Do these watchdog signals show a real problem rather than harmless noise?"
TRIAGE_Q_MODEL = (
    "Are these watchdog signals caused by a decision model being wrong, too weak or "
    "unavailable, rather than by workflows, infrastructure or the T3 server?"
)
TRIAGE_Q_CHECKS = "Would switching off all agent checks stop the harm these watchdog signals describe?"


@dataclass(frozen=True)
class WatchdogCandidates:
    """What the watchdog's deterministic scan found in the last hour."""

    agent_check_errors: int
    workflow_failures: int
    crashed_runs: int
    trace_errors: int
    details: Tuple[str, ...]
    # Added with the plane-sync, link-expiry and missed-wake checks. Optional in the input (an older watchdog omits them): absent means 0.
    plane_sync_failures: int = 0
    plane_sync_stale: int = 0
    links_expiring: int = 0
    missed_wakes: int = 0


@dataclass(frozen=True)
class TriageResult:
    severity: str
    summary: str
    recommended_action: str


def parse_candidates(obj: object) -> WatchdogCandidates:
    """Parse the watchdog's JSON summary (already decoded). Anything malformed is a ValueError: triage never guesses."""
    if not isinstance(obj, dict):
        raise ValueError("triage: input must be a JSON object")
    counts = {}
    for key in ("agentCheckErrors", "workflowFailures", "crashedRuns", "traceErrors"):
        val = obj.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ValueError(f"triage: {key} must be a non-negative integer")
        counts[key] = val
    for key in ("planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes"):
        val = obj.get(key, 0)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ValueError(f"triage: {key} must be a non-negative integer")
        counts[key] = val
    details = obj.get("details", [])
    if not isinstance(details, list) or not all(isinstance(d, str) for d in details):
        raise ValueError("triage: details must be a list of strings")
    return WatchdogCandidates(
        agent_check_errors=counts["agentCheckErrors"],
        workflow_failures=counts["workflowFailures"],
        crashed_runs=counts["crashedRuns"],
        trace_errors=counts["traceErrors"],
        details=tuple(details),
        plane_sync_failures=counts["planeSyncFailures"],
        plane_sync_stale=counts["planeSyncStale"],
        links_expiring=counts["linksExpiring"],
        missed_wakes=counts["missedWakes"],
    )


def summarize_candidates(c: WatchdogCandidates) -> str:
    """One plain sentence built from the counts alone (mechanism, not judgment)."""
    parts = [
        f"{n} {label}"
        for n, label in (
            (c.agent_check_errors, "agent-check errors"),
            (c.workflow_failures, "workflow failures"),
            (c.crashed_runs, "paused or crashed runs"),
            (c.trace_errors, "server trace errors"),
            (c.plane_sync_failures, "plane-sync sources failing twice in a row"),
            (c.plane_sync_stale, "stale plane-sync logs"),
            (c.links_expiring, "T3 links within 5 days of expiry"),
            (c.missed_wakes, "missed scheduled wakes"),
        )
        if n
    ]
    return (", ".join(parts) or "no signals") + " in the last hour"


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
