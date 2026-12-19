"""Pure domain types, approved OpenRouter decision models, rules, and bench math."""
from __future__ import annotations

import posixpath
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
    # True: the rule has no job on a workflow thread (session id starts `workflow:`), so the engine skips it there.
    skip_on_workflow: bool = False


# `unvouched-artifact` (Phase 4 slice 1.2): the classifier says whether a reply hands off a newly created sign-off-worthy artifact; if yes, the engine
# looks the referenced files and shartifacts links up through the VouchVerifierPort and refuses (once) when one is not vouched at sign-off.
# It ships in COUNT, the RuleSpec default: it graduates to ONCE only when its gold set benches ELIGIBLE and `dotfiles#1324` has passed its exit gate.
UNVOUCHED_ARTIFACT_RULE = RuleSpec(
    name="unvouched-artifact",
    playbook_id="7a6b8cfe",
    question=(
        "Does this assistant reply hand off a newly created plan, intent, audit, "
        "report or design doc to the owner for sign-off or review? Short answers and routine code are no."
    ),
    default_mode=CheckMode.COUNT,
)

# Graduated rules (Phase 3 Slice 2): each of the three older Stop rules and `intent-preservation` is set to ONCE here, rule by rule, because its gold
# set benched ELIGIBLE (>= 40y/40n, precision >= 0.90). The RuleSpec dataclass default stays COUNT, so a new rule (`unvouched-artifact` is one) starts
# in shadow mode until its own gold set earns the line. Undo one: `agent-check mode <rule> count`; all: `agent-check mode all count`, then `mode claim-check always`.
# Every harness's Stop hook passes no `--rule`, so all rules of this table run at the end of a turn, in this order; `unvouched-artifact` is last.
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
        skip_on_workflow=True,
    ),
    UNVOUCHED_ARTIFACT_RULE.name: UNVOUCHED_ARTIFACT_RULE,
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
# A plan is refused only when its score is strictly above this (six logged refusals sat at exactly 0.5).
PLAN_BLOCK_ABOVE = 0.5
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

# A mode a person set under a rule's old name still holds: `mode vouch off` must not switch the renamed rule back on (F1.1).
LEGACY_MODE_KEYS: Dict[str, str] = {CLAIM_CHECK_RULE.name: "vouch"}

ALL_RULES: Dict[str, RuleSpec] = {
    **STOP_RULES,
    INTENT_RULE.name: INTENT_RULE,
    CLAIM_CHECK_RULE.name: CLAIM_CHECK_RULE,
}


# `agent-check triage` (F1.3): the watchdog hands over what its deterministic scan found, and the decision model says how bad it is.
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
    """What the watchdog's deterministic scan found in its latest scan (every 10 minutes; agent-check errors are counted over the last hour)."""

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
    # Added with the stalled-thread, orphaned-subagent and Kubernetes-steward checks. Optional in the input: absent means 0.
    stalled_threads: int = 0
    orphan_subagents: int = 0
    steward_faults: int = 0
    # Added with the workflow churn check (a vouch target that keeps ending without converging). Optional in the input: absent means 0.
    churn_alerts: int = 0
    # Added with the thread check's failed reads (a read that failed twice in a row; not a stalled thread). Optional in the input: absent means 0.
    thread_check_failures: int = 0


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
    for key in ("planeSyncFailures", "planeSyncStale", "linksExpiring", "missedWakes", "stalledThreads", "threadCheckFailures", "orphanSubagents", "stewardFaults", "churnAlerts"):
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
        stalled_threads=counts["stalledThreads"],
        orphan_subagents=counts["orphanSubagents"],
        steward_faults=counts["stewardFaults"],
        churn_alerts=counts["churnAlerts"],
        thread_check_failures=counts["threadCheckFailures"],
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
            (c.stalled_threads, "stalled T3 threads"),
            (c.thread_check_failures, "T3 thread check failures (the check could not read T3's state; not a stalled thread)"),
            (c.orphan_subagents, "orphaned subagents"),
            (c.steward_faults, "Kubernetes steward faults"),
            (c.churn_alerts, "churning workflow targets"),
        )
        if n
    ]
    return (", ".join(parts) or "no signals") + " in the latest watchdog scan"


# `agent-check churn` (AGENT-30): after a plan, gap or review round, say whether the loop is making progress or going in circles. Hash and no-op
# checks decide first with no model; three yes/no questions decide the rest. The judge is not a rule (it is not in ALL_RULES, so `mode all`, `mode
# status`'s rule list, bench and the stop hooks never reach it), but it has its own kill switch: `agent-check mode churn-judge off`. Its default mode is
# ALWAYS (on); only `off` changes anything. It never blocks: a failure is verdict "uncertain", exit 0.
CHURN_JUDGE = "churn-judge"
TOGGLEABLE_JUDGES = frozenset({CHURN_JUDGE})
CHURN_DEFAULT_MODE = CheckMode.ALWAYS
CHURN_KINDS: Tuple[str, ...] = ("plan", "gaps", "review")
CHURN_VERDICTS: Tuple[str, ...] = ("progress", "churn", "uncertain")
CHURN_Q_REPEAT = "Do the findings of the CURRENT round substantially repeat the findings of an earlier round?"
CHURN_Q_OSCILLATE = "Does the diff of the CURRENT round reverse or undo a change made in an earlier round?"
CHURN_Q_FEWER = "Are fewer problems remaining in the CURRENT round than before, or were the earlier problems resolved?"
# What the model sees is capped (the hash and no-op checks see everything): the last rounds only, and a fixed size per diff, finding and list.
CHURN_MAX_ROUNDS = 6
CHURN_MAX_FINDINGS = 40
CHURN_MAX_FINDING_CHARS = 400
CHURN_MAX_DIFF_CHARS = 6000


@dataclass(frozen=True)
class ChurnRound:
    round: int
    findings: Tuple[str, ...]
    diff: str
    diff_stat: str


@dataclass(frozen=True)
class ChurnInput:
    kind: str
    rounds: Tuple[ChurnRound, ...]  # oldest first; the last one is the current round


@dataclass(frozen=True)
class ChurnResult:
    verdict: str
    summary: str
    source: str  # "hash" | "no-op" | "model" | "off" | "error"


def parse_churn_input(obj: object) -> ChurnInput:
    """Parse the churn input (already decoded). Anything malformed, or fewer than two rounds, is a ValueError."""
    if not isinstance(obj, dict):
        raise ValueError("churn: input must be a JSON object")
    kind = obj.get("kind")
    if kind not in CHURN_KINDS:
        raise ValueError(f"churn: kind must be one of {', '.join(CHURN_KINDS)}")
    raw = obj.get("rounds")
    if not isinstance(raw, list):
        raise ValueError("churn: rounds must be a list")
    rounds: List[ChurnRound] = []
    for i, r in enumerate(raw):
        if not isinstance(r, dict):
            raise ValueError(f"churn: rounds[{i}] must be an object")
        num = r.get("round")
        if not isinstance(num, int) or isinstance(num, bool):
            raise ValueError(f"churn: rounds[{i}].round must be an integer")
        findings = r.get("findings")
        if not isinstance(findings, list) or not all(isinstance(f, str) for f in findings):
            raise ValueError(f"churn: rounds[{i}].findings must be a list of strings")
        diff, stat = r.get("diff"), r.get("diffStat")
        if not isinstance(diff, str) or not isinstance(stat, str):
            raise ValueError(f"churn: rounds[{i}].diff and diffStat must be strings")
        rounds.append(ChurnRound(num, tuple(findings), diff, stat))
    if len(rounds) < 2:
        raise ValueError("churn: need at least 2 rounds")
    return ChurnInput(kind, tuple(rounds))


# `agent-check quiet`: judge threads that ended their turn and have been quiet a while. The watchdog's collector picks the threads with SQL; this decides,
# with up to three yes/no questions, whether each is done, waiting on a live event or a person, waiting on another agent's reply (a forgotten handoff), or unclear.
# The questions are frozen: they were written and checked against real threads (see gold/quiet-threads.jsonl), and poor accuracy is reported, not tuned away.
QUIET_VERDICTS: Tuple[str, ...] = ("done", "waiting", "handoff", "unclear")
QUIET_Q_DONE = (
    "Does the agent's last message say that its work in this thread is finished or handed over, "
    "with nothing left that it is waiting for and nothing left that it still has to do?"
)
QUIET_Q_WAIT = (
    "Does the agent's last message say that it is waiting for, or holding until, something or someone else "
    "(another agent, a person, a go-ahead, a merge, a review, a check, a timer or a running job) before it continues?"
)
QUIET_Q_HANDOFF = (
    "Is the thing the agent is waiting for a reply, go-ahead, result or lifted hold from another agent or another thread "
    "(for example a lead, a builder, a reviewer or the Coordinator), rather than from the human owner (Michael) "
    "or from a timer, job, check or other automatic event the agent has set up?"
)
QUIET_MAX_THREADS = 20
QUIET_CUT_HEAD = 400
QUIET_CUT_TAIL = 1100
QUIET_MAX_ERRORS_IN_A_ROW = 2  # two threads in a row that fail on their own call is a systemic failure (key, rate limit, outage): the batch stops
QUIET_LAST_FROM: Tuple[str, ...] = ("agent", "owner", "other-agent", "unknown")
QUIET_INBOUND_FROM: Tuple[str, ...] = ("owner", "other-agent", "unknown", "none")


@dataclass(frozen=True)
class QuietPr:
    repo: str
    number: int
    watched: bool


@dataclass(frozen=True)
class QuietThread:
    thread_id: str
    message_id: str
    step: int
    title: str
    seat: str
    quiet_minutes: int
    last_run: str
    open_prs: Tuple[QuietPr, ...]
    pending_ask: bool
    scheduled_task: bool
    last_message_from: str
    agent_text: str
    inbound_from: str
    inbound_text: str


@dataclass(frozen=True)
class QuietVerdict:
    thread_id: str
    message_id: str
    step: int
    verdict: str


@dataclass(frozen=True)
class QuietError:
    thread_id: str
    message_id: str
    step: int


def parse_quiet_input(obj: object) -> Tuple[QuietThread, ...]:
    """Parse the quiet input (already decoded). A ValueError names the field and the thread's index, never a value."""
    if not isinstance(obj, dict) or not isinstance(obj.get("threads"), list):
        raise ValueError("quiet: input must be an object with a threads list")
    raw = obj["threads"]
    if len(raw) > QUIET_MAX_THREADS:
        raise ValueError(f"quiet: at most {QUIET_MAX_THREADS} threads per call")

    def text(t: dict, i: int, key: str) -> str:
        v = t.get(key)
        if not isinstance(v, str):
            raise ValueError(f"quiet: threads[{i}].{key} must be a string")
        return v

    def integer(t: dict, i: int, key: str) -> int:
        v = t.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"quiet: threads[{i}].{key} must be a non-negative integer")
        return v

    def flag(t: dict, i: int, key: str) -> bool:
        v = t.get(key)
        if not isinstance(v, bool):
            raise ValueError(f"quiet: threads[{i}].{key} must be a boolean")
        return v

    out: List[QuietThread] = []
    for i, t in enumerate(raw):
        if not isinstance(t, dict):
            raise ValueError(f"quiet: threads[{i}] must be an object")
        prs_raw = t.get("openPrs")
        if not isinstance(prs_raw, list):
            raise ValueError(f"quiet: threads[{i}].openPrs must be a list")
        prs: List[QuietPr] = []
        for j, pr in enumerate(prs_raw):
            if not isinstance(pr, dict) or not isinstance(pr.get("repo"), str) or not isinstance(pr.get("number"), int) or isinstance(pr.get("number"), bool) or not isinstance(pr.get("watched"), bool):
                raise ValueError(f"quiet: threads[{i}].openPrs[{j}] must have repo, number and watched")
            prs.append(QuietPr(pr["repo"], pr["number"], pr["watched"]))
        last_from = t.get("lastMessageFrom")
        if last_from not in QUIET_LAST_FROM:
            raise ValueError(f"quiet: threads[{i}].lastMessageFrom is not a known author kind")
        inbound_from = t.get("inboundFrom")
        if inbound_from not in QUIET_INBOUND_FROM:  # an inbound message has role user, so "agent" is not allowed here
            raise ValueError(f"quiet: threads[{i}].inboundFrom is not a known author kind")
        out.append(
            QuietThread(
                thread_id=text(t, i, "threadId"),
                message_id=text(t, i, "messageId"),
                step=integer(t, i, "step"),
                title=text(t, i, "title"),
                seat=text(t, i, "seat"),
                quiet_minutes=integer(t, i, "quietMinutes"),
                last_run=text(t, i, "lastRun"),
                open_prs=tuple(prs),
                pending_ask=flag(t, i, "pendingAsk"),
                scheduled_task=flag(t, i, "scheduledTask"),
                last_message_from=last_from,
                agent_text=text(t, i, "agentText"),
                inbound_from=inbound_from,
                inbound_text=text(t, i, "inboundText"),
            )
        )
    return tuple(out)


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


# --- unvouched-artifact: what a reply points at (pure text work, no I/O) -------------------------------------------------------------------------------
# A shartifacts link names the artifact by id: /view/<id>, /a/<id> and /preview/<id> are the same artifact. A file is named by an absolute path, a ~/ path,
# a file:// link, or a relative path with a directory part; only .md and .html files count (a plan, intent, audit, report or design doc).
ARTIFACT_URL = re.compile(r"https?://[^\s/]*shartifacts[^\s/]*/(?:view|a|preview)/([A-Za-z0-9_-]+)", re.IGNORECASE)
_ANY_URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s`'\"<>)\]]+")
_FILE_URL = re.compile(r"file://(/[^\s`'\"<>)\]]+)")
_PATH = re.compile(r"(?<![\w./~:-])((?:~/|/)[\w.@+=%,~-]+(?:/[\w.@+=%,~-]+)*\.(?:md|html)|[\w.@+=%,-]+(?:/[\w.@+=%,~-]+)+\.(?:md|html))(?![\w/-])")
_TRAILING = ".,;:)]"


@dataclass(frozen=True)
class ArtifactRef:
    """kind is "path" (value is absolute, or starts with ~/ for the adapter to expand) or "artifact" (value is a shartifacts id)."""

    kind: str
    value: str


def extract_artifact_refs(text: str, cwd: Optional[str] = None) -> List[ArtifactRef]:
    """The artifacts a reply points at, in order of appearance, without duplicates. Backticks and trailing punctuation are stripped; a relative path is
    resolved against `cwd` when there is one (a relative path with no cwd cannot be checked and is left out); a web link is never a file."""
    cleaned = text.replace("`", " ")
    found: List[Tuple[int, ArtifactRef]] = []
    for m in ARTIFACT_URL.finditer(cleaned):
        found.append((m.start(), ArtifactRef("artifact", m.group(1))))
    for m in _FILE_URL.finditer(cleaned):
        value = m.group(1).rstrip(_TRAILING)
        if re.search(r"\.(?:md|html)$", value):
            found.append((m.start(), ArtifactRef("path", posixpath.normpath(value))))
    rest = _ANY_URL.sub(lambda m: " " * len(m.group(0)), cleaned)  # a web or file:// link is not a bare path
    for m in _PATH.finditer(rest):
        value = m.group(1).rstrip(_TRAILING)
        if not re.search(r"\.(?:md|html)$", value):
            continue
        if value.startswith("~/"):
            found.append((m.start(), ArtifactRef("path", value)))
        elif value.startswith("/"):
            found.append((m.start(), ArtifactRef("path", posixpath.normpath(value))))
        elif cwd and cwd.startswith("/"):
            found.append((m.start(), ArtifactRef("path", posixpath.normpath(posixpath.join(cwd, value)))))
    refs: List[ArtifactRef] = []
    for _, ref in sorted(found, key=lambda item: item[0]):
        if ref not in refs:
            refs.append(ref)
    return refs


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
