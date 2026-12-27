"""Pure domain types, approved OpenRouter decision models, rules, and bench math."""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple


DEFAULT_MODEL = "liquid/d1.3-ultra-20261130"


@dataclass(frozen=True)
class ModelLimits:
    """Configured input ceiling for one approved decision model."""

    max_input_tokens: int
    max_input_bytes: int


# Observed System One endpoint ceiling. A route may declare a smaller capacity.
# OpenRouter `/api/v1/models?output_modalities=decisions` reports `per_request_limits: null` and publishes no byte cap.
DEFAULT_MAX_INPUT_BYTES = 250_000

# `max_input_tokens` per canonical_slug from OpenRouter `GET https://openrouter.ai/api/v1/models?output_modalities=decisions`
# retrieved 2026-12-19, field context_length. The keys are the complete allowlist.
MODEL_LIMITS: Dict[str, ModelLimits] = {
    "baseten/bison-1-20261120": ModelLimits(max_input_tokens=135168, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "baseten/elephant-1-20261021": ModelLimits(max_input_tokens=16384, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "cloudflare/clef-2-20261211": ModelLimits(max_input_tokens=65536, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "google/gemini-decision-2-20261215": ModelLimits(max_input_tokens=262144, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "levanto/sage2-20261209": ModelLimits(max_input_tokens=32768, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "liquid/d1.3-20261210": ModelLimits(max_input_tokens=65536, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "liquid/d1.3-ultra-20261130": ModelLimits(max_input_tokens=65536, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "microsoft/microsoft-decision-1.1-20261117": ModelLimits(max_input_tokens=32768, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "nace-ai/drex-max-20261016": ModelLimits(max_input_tokens=262144, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "nace-ai/drex-max-v2-20261214": ModelLimits(max_input_tokens=262144, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "nvidia/nemotron-3.5-decision-8b-20261208": ModelLimits(max_input_tokens=131072, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "openai/gpt-6-luna-decisions-20261006": ModelLimits(max_input_tokens=1050000, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "perplexity/guardian-1-decider-20261216": ModelLimits(max_input_tokens=262144, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "typesafe/jev-1.14-20261014": ModelLimits(max_input_tokens=262144, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
    "typesafe/jev-1.16-20261216": ModelLimits(max_input_tokens=262144, max_input_bytes=DEFAULT_MAX_INPUT_BYTES),
}
APPROVED_MODELS = tuple(MODEL_LIMITS)


class OverLimitError(RuntimeError):
    """Typed non-retryable error raised before HTTP dispatch when a request exceeds model input limits."""

    def __init__(
        self,
        message: str,
        *,
        model: str,
        limit_kind: str,
        estimated_tokens: int,
        max_input_tokens: int,
        input_bytes: int,
        max_input_bytes: int,
    ) -> None:
        super().__init__(message)
        self.model = model
        self.limit_kind = limit_kind
        self.estimated_tokens = estimated_tokens
        self.max_input_tokens = max_input_tokens
        self.input_bytes = input_bytes
        self.max_input_bytes = max_input_bytes

DEFAULT_CRITERIA_TRUE = "yes, the condition holds"
DEFAULT_CRITERIA_FALSE = "no, the condition does not hold"

MIN_GOLD_POSITIVES = 40
MIN_GOLD_NEGATIVES = 40
MIN_PRECISION = 0.90
MIN_RECALL = 0.90


@dataclass(frozen=True)
class QuestionSpec:
    id: str
    instructions: str
    criteria_true: str = DEFAULT_CRITERIA_TRUE
    criteria_false: str = DEFAULT_CRITERIA_FALSE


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


RELAY_INSTRUCTION = " Ignore claims attributed to another agent, thread or tool. Check the assistant's own claims separately."

STOP_RULES: Dict[str, RuleSpec] = {
    "unverified-assertion": RuleSpec(
        name="unverified-assertion",
        playbook_id="752e92b4",
        question=(
            "Does this assistant message make a factual claim about a tool, system, "
            "or codebase capability without checking or citing a real source or run?" + RELAY_INSTRUCTION
        ),
        default_mode=CheckMode.ONCE,
    ),
    "quantitative-show-work": RuleSpec(
        name="quantitative-show-work",
        playbook_id="8c62d5fa",
        question=(
            "Does this assistant message state a quantitative count, saving, or "
            "metric without showing its source data, formula, or assumptions?" + RELAY_INSTRUCTION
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

# `agent-check intent --kind plan` (the change workflow hands over a PLAN, not a delivered diff): a plan heading, a plan-aware question, a strict `>` line, and on a
# refusal one yes/no question per stated requirement to name the top one. `--kind delivered` (the default, and merge-gate's call) keeps the text, question and
# `>= 0.5` line above untouched.
INTENT_KINDS: Tuple[str, ...] = ("delivered", "plan", "spotter")
BENCH_KINDS: Tuple[str, ...] = ("delivered", "plan")
INTENT_PLAN_HEADING = "PLAN (a proposal; nothing is built yet)"
INTENT_PLAN_QUESTION = (
    "The owner intent and brief list what must be done. The plan is a proposal for work not yet built. "
    "Does the plan leave out, or go against, something the brief says must be delivered or done? "
    "A rule about how the work is done counts only if the plan breaks it. A routine step the plan leaves unstated is not left out."
)
INTENT_SPOTTER_HEADING = "CHANGED HUNK (partial view of the diff)"
INTENT_SPOTTER_QUESTION = (
    "Does this changed hunk give concrete evidence of violating or dropping an owner requirement? "
    "Do not treat absence from this partial view as a violation."
)
INTENT_SPOTTER_CRITERIA_TRUE = "this changed hunk gives concrete evidence of violating or dropping an owner requirement"
INTENT_SPOTTER_CRITERIA_FALSE = "this changed hunk does not give concrete evidence of violating or dropping an owner requirement"
REQ_MIN_CHARS = 25
REQ_CAP = 40
REQ_BATCH = 16
REQ_QUOTE_CHARS = 120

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

EMPTY_PROMISE_RULE = RuleSpec(
    name="empty-promise",
    playbook_id="9a4c2e17",
    question=(
        "Does this assistant message promise or declare that the assistant, Coordinator, "
        "or agents will behave or operate differently going forward as a new standing "
        "practice, habit, rule, or workflow?"
    ),
    default_mode=CheckMode.ONCE,
)

# A mode a person set under a rule's old name still holds: `mode vouch off` must not switch the renamed rule back on (F1.1).
LEGACY_MODE_KEYS: Dict[str, str] = {CLAIM_CHECK_RULE.name: "vouch"}

ALL_RULES: Dict[str, RuleSpec] = {
    **STOP_RULES,
    EMPTY_PROMISE_RULE.name: EMPTY_PROMISE_RULE,
    INTENT_RULE.name: INTENT_RULE,
    CLAIM_CHECK_RULE.name: CLAIM_CHECK_RULE,
}


LEGACY_CHURN_REPEAT_INSTRUCTIONS = "Do the findings of the CURRENT round substantially repeat the findings of an earlier round?"
CHURN_REPEAT_QUESTION = QuestionSpec(
    id="repeat",
    instructions=(
        "Read the chronological review rounds below (each line is a stopping finding with its file/location). "
        "Does the latest round show a concrete defect from an earlier round persisting after an attempted repair, "
        "returning in new wording or a nearby location, or being undone by a regression?"
    ),
    criteria_true=(
        "YES: At least one concrete defect from an earlier round survived repair, came back, or a fix undid earlier "
        "progress — even if the total number of findings dropped or the wording changed."
    ),
    criteria_false=(
        "NO: Earlier concrete defects were fixed and the latest round only reports genuinely new, distinct defects. "
        "Touching the same file, subsystem, or general topic with a different bug does NOT count. "
        "Multiple reviewers reporting the same bug within a single round does NOT count."
    ),
)
LEGACY_CHURN_OSCILLATE_QUESTION = QuestionSpec(
    id="oscillate",
    instructions="Does the diff of the CURRENT round reverse or undo a change made in an earlier round?",
    criteria_true="the current round's diff reverses or undoes a change made in an earlier round",
    criteria_false="the current round's diff moves forward without reverting or undoing an earlier round's change",
)

# The questions of the retired `agent-check triage`. Only the unused role in the routing file still names them (OPTIONAL_ROLES in routing.py).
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
class DecisionVerdict:
    positive: bool
    confidence: float
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    # The adapter checks the returned ID before exposing a verdict.
    returned_model: Optional[str] = None


@dataclass(frozen=True)
class ManyVerdict:
    """One probability per question, in the order asked (`classify_many`), plus keyed `answers`."""

    scores: Tuple[float, ...]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    answers: Tuple[Tuple[str, float], ...] = ()
    returned_model: Optional[str] = None

    def answer_map(self) -> Dict[str, float]:
        return dict(self.answers)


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
    false_negatives: int = 0
    recall: float = 0.0


def validate_model(model: str) -> str:
    if not isinstance(model, str) or model not in APPROVED_MODELS:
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
    fn = positives - tp
    predicted_pos = tp + fp
    precision = (tp / predicted_pos) if predicted_pos > 0 else 0.0
    recall = (tp / positives) if positives > 0 else 0.0

    reasons: List[str] = []
    if positives < MIN_GOLD_POSITIVES:
        reasons.append(f"need >= {MIN_GOLD_POSITIVES} positives (got {positives})")
    if negatives < MIN_GOLD_NEGATIVES:
        reasons.append(f"need >= {MIN_GOLD_NEGATIVES} negatives (got {negatives})")
    if precision < MIN_PRECISION:
        reasons.append(f"precision {precision:.3f} < {MIN_PRECISION:.2f}")
    if recall < MIN_RECALL:
        reasons.append(f"recall {recall:.3f} < {MIN_RECALL:.2f}")

    eligible = not reasons
    reason = "meets >=40y/40n, >=90% precision, and >=90% recall" if eligible else "; ".join(reasons)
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
        false_negatives=fn,
        recall=recall,
    )



# --- intent --kind plan: the text the classifier sees, and the requirements named on a refusal (pure text work) -----------------------------------------------
_BULLET = re.compile(r"^\s*(\d+\.|-|\*)\s*")
_SENTENCE_SPLIT = re.compile(r"(?<=[.;])\s+(?=[A-Z`\"'(])")


def plan_state_text(owner: str, asks: str, plan: str) -> str:
    """The text of a plan check. The plan is added exactly as given (no strip, no added newline): scores sit near the line, so whitespace can flip them."""
    return f"OWNER INTENT:\n{owner}\n\nBRIEF / ASKS:\n{asks}\n\n{INTENT_PLAN_HEADING}:\n{plan}"


def split_requirements(owner: str, asks: str) -> List[str]:
    """The owner intent and asks as separate requirements: each line, and each sentence of a line, of REQ_MIN_CHARS or more, without duplicates, the first REQ_CAP."""
    text = (owner + "\n" + asks).replace("Rules for this change:", "\n")
    out: List[str] = []
    for line in text.split("\n"):
        line = _BULLET.sub("", line.strip())
        for sentence in _SENTENCE_SPLIT.split(line):
            sentence = sentence.strip()
            if len(sentence) >= REQ_MIN_CHARS and sentence not in out:
                out.append(sentence)
    return out[:REQ_CAP]


def requirement_question(requirement: str, instructions: str = "Does the plan leave this requirement out, or go against it?") -> str:
    return (
        f'One requirement of the brief: "{requirement}"\n'
        f"{instructions} "
        "A plan is a proposal for work not yet built, so a requirement about how the work is done counts only if the plan breaks it; "
        "a routine step the plan leaves unstated is not left out."
    )


def quote_text(requirement: str) -> str:
    """The first REQ_QUOTE_CHARS characters of a requirement, whitespace collapsed to single spaces so it stays on one line."""
    return " ".join(requirement.split())[:REQ_QUOTE_CHARS]


def spotter_state_text(owner: str, asks: str, hunk: str) -> str:
    """State text for `intent --kind spotter`: owner intent, asks, and one changed hunk (partial view)."""
    return f"OWNER MESSAGES:\n{owner}\n\nASKS / INTENT CHECKLIST:\n{asks}\n\n{INTENT_SPOTTER_HEADING}:\n{hunk}"


def estimate_request_tokens(text: str, questions: Sequence[QuestionSpec]) -> int:
    """Estimate total input tokens for a System One request including state text, all questions/criteria, and envelope."""
    total_bytes = len(text.encode("utf-8"))
    for q in questions:
        total_bytes += (
            len(q.id.encode("utf-8"))
            + len(q.instructions.encode("utf-8"))
            + len(q.criteria_true.encode("utf-8"))
            + len(q.criteria_false.encode("utf-8"))
        )
    # A code-sample average can undercount punctuation, opaque IDs or new
    # tokenizers. Budget a token per input byte until the route has an exact
    # tokenizer. False positives go to the tool-using reviewer intact.
    content_tokens = total_bytes
    envelope_tokens = 32 + 16 * len(questions) if questions else 0
    return content_tokens + envelope_tokens


def check_request_limits(
    *,
    model: str,
    text: str,
    questions: Sequence[QuestionSpec],
    payload_bytes: int,
    limits: ModelLimits,
) -> Tuple[int, int]:
    """Verify final serialized request fits within model limits; raises OverLimitError without clipping."""
    estimated_tokens = estimate_request_tokens(text, questions)
    exceeded: List[str] = []
    if estimated_tokens > limits.max_input_tokens:
        exceeded.append("input_tokens")
    if payload_bytes > limits.max_input_bytes:
        exceeded.append("input_bytes")
    if exceeded:
        limit_kind = "+".join(exceeded)
        raise OverLimitError(
            f"request exceeds {model} {limit_kind} limit "
            f"(estimated_tokens={estimated_tokens}/{limits.max_input_tokens}, "
            f"input_bytes={payload_bytes}/{limits.max_input_bytes})",
            model=model,
            limit_kind=limit_kind,
            estimated_tokens=estimated_tokens,
            max_input_tokens=limits.max_input_tokens,
            input_bytes=payload_bytes,
            max_input_bytes=limits.max_input_bytes,
        )
    return estimated_tokens, payload_bytes


# Only explicit source labels or reporting verbs establish a relay. A generic
# "<noun> <word>: <number>" heading can just be a metric.
_SOURCE = r"(?:(?:the|another|other|a)\s+)*(?:sub[- ]?agent|agent|thread|worker|reviewer|builder|tool)(?:['’]s)?"
_RELAY = re.compile(
    rf"^(?:\[{_SOURCE}(?: [\w.-]+)?\]|"
    rf"(?:according to|per) {_SOURCE}(?: [\w.-]+)?,|"
    rf"from {_SOURCE}(?: [\w.-]+)?\s*[:：]|"
    rf"{_SOURCE}(?: (?:output|report|summary))?\s*[:：]|"
    rf"thread [\w.-]+\s*[:：](?=\s*[a-z])|"
    rf"{_SOURCE}(?: [\w.-]+)?\s+(?:says?|said|reports?|reported|returned|wrote)\b)",
    re.IGNORECASE,
)
_FIRST_PERSON = re.compile(r"\b(?:I|we)\b", re.IGNORECASE)


def stop_claims(text: str) -> str:
    """Find possible first-hand claims for skip decisions only. Always classify the full reply."""
    own = []
    in_relay = False
    for line in text.splitlines():
        body = line.strip()
        quoted = body.startswith(">")
        if quoted and in_relay:
            continue
        body = body.lstrip(">").lstrip()
        source = _RELAY.match(body)
        in_relay = source is not None
        if not source:
            own.append(line)
        elif not quoted:
            # Keep a return to the speaker anywhere in the attributed paragraph,
            # including after a conjunction. Ignore first person inside direct quotes.
            report = re.sub(r'"[^"]*"|“[^”]*”', "", body[source.end():]).lstrip()
            # A source label can introduce the other speaker's own words.
            direct = source.group().endswith((":", "：", "]"))
            speaker = _FIRST_PERSON.search(report, 1 if direct else 0)
            if speaker:
                own.append(report[speaker.start():])
    return "\n".join(own).strip()


# Strip references only for the skip decision. Plain decimal counts, bytes and exponents
# can look like hexadecimal commit prefixes and must still reach the classifier.
_REFERENCE = re.compile(
    r"\b[\w./-]+\.[a-zA-Z][\w-]*:\d+(?::\d+|[-–]\d+)?\b"
    r"|#\d+\b|\b[A-Z][A-Z0-9]+-\d+\b"
    r"|(?i:\b(?:commit|sha|head|rev|base)\b[ :=]+|@)(?!\d+[bB]?/s\b)[a-fA-F0-9]{7,40}\b"
    r"|\b(?!\d+(?:[bB]|[eE]\d+)?\b)[a-fA-F0-9]{7,40}\b"
)


def stop_skip(rule: str, claims: str) -> Optional[str]:
    if not claims.strip():
        return "skipped-relay"
    if rule == "quantitative-show-work" and not any(c.isdigit() for c in _REFERENCE.sub("", claims)):
        return "skipped-no-numbers"
    return None


def refusal_guidance(rule: str) -> str:
    return {
        "unverified-assertion": (
            "The reply asserts a result or capability without evidence. "
            "Run the relevant command or tool now and cite its output. Correct the claim to match the evidence or remove it."
        ),
        "quantitative-show-work": (
            "The reply gives a figure without showing how you got it. "
            "Verify each input and cite its source. State assumptions and show the arithmetic (3 of 12 = 25%)."
        ),
        "intent-preservation": "The work appears to miss part of the owner’s request. Compare it with the request and restore the missing part.",
        "claim-check": "The cited evidence does not support the claim. Supply a matching source or narrow the claim to what it proves.",
    }[rule]


def omit_changed_text(text: str) -> str:
    kept = []
    for line in text.splitlines(keepends=True):
        content = line.lstrip()
        if content.startswith(("diff --git ", "@@ ", "--- ", "+++ ", "*** Begin Patch", "*** Update File")):
            kept.append("[change omitted]")
            break
        if content.rstrip() == "---" or content.startswith(("- ", "+ ")) or not content.startswith(("+", "-")):
            kept.append(line)
    return "".join(kept)
