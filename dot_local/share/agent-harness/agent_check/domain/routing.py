"""Pure System One routing schema, validation, calibration, and rollback derivation (zero I/O)."""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

from agent_check.domain.models import (
    CHURN_Q_FEWER,
    CHURN_Q_OSCILLATE,
    CHURN_Q_REPEAT,
    CLAIM_CHECK_RULE,
    DEFAULT_MODEL,
    INTENT_PLAN_QUESTION,
    INTENT_RULE,
    QUIET_Q_DONE,
    QUIET_Q_HANDOFF,
    QUIET_Q_WAIT,
    STOP_RULES,
    TRIAGE_Q_CHECKS,
    TRIAGE_Q_CRITICAL,
    TRIAGE_Q_MODEL,
    TRIAGE_Q_REAL,
    QuestionSpec,
    validate_model,
)


SCHEMA_VERSION = 1
REQUIRED_ROLES: Tuple[str, ...] = ("stop", "churn", "quiet", "triage", "intent", "claim-check")
BATCHED_ROLES: Tuple[str, ...] = ("stop", "churn", "quiet", "triage")
VALID_STATUSES: Tuple[str, ...] = ("active", "disabled")
MAX_BATCH_LIMIT = 16

REQUIRED_QUESTION_IDS: Dict[str, Tuple[str, ...]] = {
    "stop": ("unverified-assertion", "quantitative-show-work", "unlinked-report", "unvouched-artifact"),
    "churn": ("repeat", "oscillate", "fewer"),
    "quiet": ("done", "wait", "handoff"),
    "triage": ("critical", "real", "model", "checks"),
    "intent": ("delivered", "plan", "requirement"),
    "claim-check": ("claim-check",),
}


@dataclass(frozen=True)
class CriteriaSpec:
    true: str
    false: str


@dataclass(frozen=True)
class QuestionRoute:
    instructions: str
    criteria: CriteriaSpec


@dataclass(frozen=True)
class CalibratorSpec:
    type: str = "identity"


@dataclass(frozen=True)
class RoleRoute:
    role: str
    model: str
    status: str
    batch_limit: int
    max_latency_ms: int
    calibrator: CalibratorSpec
    t_low: float
    t_high: float
    questions: Tuple[Tuple[str, QuestionRoute], ...]

    def question_map(self) -> Dict[str, QuestionRoute]:
        return dict(self.questions)

    def question(self, qid: str) -> QuestionRoute:
        qmap = self.question_map()
        if qid not in qmap:
            raise ValueError(f"routing role {self.role!r} has no question {qid!r}")
        return qmap[qid]

    def question_spec(self, qid: str, *, spec_id: Optional[str] = None, instructions_override: Optional[str] = None) -> QuestionSpec:
        q = self.question(qid)
        return QuestionSpec(
            id=spec_id or qid,
            instructions=q.instructions if instructions_override is None else instructions_override,
            criteria_true=q.criteria.true,
            criteria_false=q.criteria.false,
        )

    def require_active(self) -> RoleRoute:
        if self.status != "active":
            raise ValueError(f"routing role {self.role!r} is disabled")
        return self


@dataclass(frozen=True)
class RoutingConfig:
    schema_version: int
    roles: Tuple[Tuple[str, RoleRoute], ...]

    def role_map(self) -> Dict[str, RoleRoute]:
        return dict(self.roles)

    def role(self, name: str) -> RoleRoute:
        rmap = self.role_map()
        if name not in rmap:
            raise ValueError(f"routing config missing role {name!r}")
        return rmap[name]


def role_for_rule(rule: str) -> str:
    if rule in STOP_RULES:
        return "stop"
    if rule == INTENT_RULE.name:
        return "intent"
    if rule == CLAIM_CHECK_RULE.name:
        return "claim-check"
    raise ValueError(f"unknown rule: {rule!r}")


def _require_non_empty_str(val: object, label: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"routing: {label} must be a non-empty string")
    return val


def _require_int_in_range(val: object, label: str, lo: int, hi: Optional[int] = None) -> int:
    if type(val) is not int or val < lo or (hi is not None and val > hi):
        bound = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ValueError(f"routing: {label} must be an integer {bound}")
    return val


def _require_prob(val: object, label: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"routing: {label} must be a finite number in [0, 1]")
    num = float(val)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        raise ValueError(f"routing: {label} must be a finite number in [0, 1]")
    return num


def parse_routing_config(raw: object) -> RoutingConfig:
    """Validate and parse a System One v1 routing document."""
    if not isinstance(raw, dict):
        raise ValueError("routing: config must be a JSON object")
    expected_top = {"schema_version", "roles"}
    if set(raw.keys()) != expected_top:
        raise ValueError("routing: config must contain exactly schema_version and roles")
    if type(raw.get("schema_version")) is not int or raw.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"routing: schema_version must be {SCHEMA_VERSION}")
    roles_obj = raw.get("roles")
    if not isinstance(roles_obj, dict) or set(roles_obj.keys()) != set(REQUIRED_ROLES):
        raise ValueError(f"routing: roles must contain exact keys {', '.join(REQUIRED_ROLES)}")

    role_keys = {"model", "status", "batch_limit", "max_latency_ms", "calibrator", "t_low", "t_high", "questions"}
    parsed_roles: List[Tuple[str, RoleRoute]] = []
    for role_name in REQUIRED_ROLES:
        r_raw = roles_obj[role_name]
        if not isinstance(r_raw, dict):
            raise ValueError(f"routing: roles.{role_name} must be an object")
        if set(r_raw.keys()) != role_keys:
            raise ValueError(f"routing: roles.{role_name} has missing or unexpected keys")

        model = r_raw["model"]
        if not isinstance(model, str):
            raise ValueError(f"routing: roles.{role_name}.model must be a string")
        validate_model(model)

        status = r_raw["status"]
        if status not in VALID_STATUSES:
            raise ValueError(f"routing: roles.{role_name}.status must be one of {', '.join(VALID_STATUSES)}")

        batch_limit = _require_int_in_range(r_raw["batch_limit"], f"roles.{role_name}.batch_limit", 1, MAX_BATCH_LIMIT)
        max_latency_ms = _require_int_in_range(r_raw["max_latency_ms"], f"roles.{role_name}.max_latency_ms", 1)

        cal_raw = r_raw["calibrator"]
        if not isinstance(cal_raw, dict) or cal_raw != {"type": "identity"}:
            raise ValueError(f"routing: roles.{role_name}.calibrator must be {{\"type\": \"identity\"}}")

        t_low = _require_prob(r_raw["t_low"], f"roles.{role_name}.t_low")
        t_high = _require_prob(r_raw["t_high"], f"roles.{role_name}.t_high")
        if t_low > t_high:
            raise ValueError(f"routing: roles.{role_name}.t_low ({t_low}) must be <= t_high ({t_high})")

        q_raw = r_raw["questions"]
        req_qids = REQUIRED_QUESTION_IDS[role_name]
        if not isinstance(q_raw, dict) or set(q_raw.keys()) != set(req_qids):
            raise ValueError(f"routing: roles.{role_name}.questions must contain exact keys {', '.join(req_qids)}")

        parsed_qs: List[Tuple[str, QuestionRoute]] = []
        for qid in req_qids:
            q_item = q_raw[qid]
            if not isinstance(q_item, dict) or set(q_item.keys()) != {"instructions", "criteria"}:
                raise ValueError(f"routing: roles.{role_name}.questions.{qid} must contain instructions and criteria")
            instr = _require_non_empty_str(q_item["instructions"], f"roles.{role_name}.questions.{qid}.instructions")
            crit = q_item["criteria"]
            if not isinstance(crit, dict) or set(crit.keys()) != {"true", "false"}:
                raise ValueError(f"routing: roles.{role_name}.questions.{qid}.criteria must have true and false")
            c_true = _require_non_empty_str(crit["true"], f"roles.{role_name}.questions.{qid}.criteria.true")
            c_false = _require_non_empty_str(crit["false"], f"roles.{role_name}.questions.{qid}.criteria.false")
            if c_true.strip() == c_false.strip():
                raise ValueError(f"routing: roles.{role_name}.questions.{qid}.criteria true and false must be contrastive")
            parsed_qs.append((qid, QuestionRoute(instructions=instr, criteria=CriteriaSpec(true=c_true, false=c_false))))

        parsed_roles.append(
            (
                role_name,
                RoleRoute(
                    role=role_name,
                    model=model,
                    status=status,
                    batch_limit=batch_limit,
                    max_latency_ms=max_latency_ms,
                    calibrator=CalibratorSpec(type="identity"),
                    t_low=t_low,
                    t_high=t_high,
                    questions=tuple(parsed_qs),
                ),
            )
        )
    return RoutingConfig(schema_version=SCHEMA_VERSION, roles=tuple(parsed_roles))


def default_routing_config() -> RoutingConfig:
    """Built-in v1 routing config matching the seeded file."""
    return RoutingConfig(
        schema_version=SCHEMA_VERSION,
        roles=(
            (
                "stop",
                RoleRoute(
                    role="stop",
                    model=DEFAULT_MODEL,
                    status="active",
                    batch_limit=4,
                    max_latency_ms=8000,
                    calibrator=CalibratorSpec("identity"),
                    t_low=0.5,
                    t_high=0.5,
                    questions=(
                        (
                            "unverified-assertion",
                            QuestionRoute(
                                instructions=STOP_RULES["unverified-assertion"].question,
                                criteria=CriteriaSpec(
                                    true="the reply asserts a factual claim about a tool, system, or codebase capability without checking or citing a real source or run",
                                    false="factual capability claims are backed by a checked source or run, or no such unverified claim is made",
                                ),
                            ),
                        ),
                        (
                            "quantitative-show-work",
                            QuestionRoute(
                                instructions=STOP_RULES["quantitative-show-work"].question,
                                criteria=CriteriaSpec(
                                    true="the reply states a quantitative count, saving, or metric without showing its source data, formula, or assumptions",
                                    false="every quantitative figure shows its source, formula, or assumptions, or no unsupported metric is stated",
                                ),
                            ),
                        ),
                        (
                            "unlinked-report",
                            QuestionRoute(
                                instructions=STOP_RULES["unlinked-report"].question,
                                criteria=CriteriaSpec(
                                    true="the reply delivers a multi-metric audit, report, or design for the owner without linking a published shartifacts URL",
                                    false="the reply links a published shartifacts URL or does not deliver a multi-metric audit, report, or design",
                                ),
                            ),
                        ),
                        (
                            "unvouched-artifact",
                            QuestionRoute(
                                instructions=STOP_RULES["unvouched-artifact"].question,
                                criteria=CriteriaSpec(
                                    true="the reply hands off a newly created plan, intent, audit, report, or design doc to the owner for sign-off or review",
                                    false="the reply is a short answer or routine code rather than handing off a newly created sign-off or review document",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            (
                "churn",
                RoleRoute(
                    role="churn",
                    model=DEFAULT_MODEL,
                    status="active",
                    batch_limit=3,
                    max_latency_ms=5000,
                    calibrator=CalibratorSpec("identity"),
                    t_low=0.5,
                    t_high=0.5,
                    questions=(
                        (
                            "repeat",
                            QuestionRoute(
                                instructions=CHURN_Q_REPEAT,
                                criteria=CriteriaSpec(
                                    true="the current round's findings substantially repeat findings already raised in an earlier round",
                                    false="the current round's findings are new or distinct rather than repeating earlier findings",
                                ),
                            ),
                        ),
                        (
                            "oscillate",
                            QuestionRoute(
                                instructions=CHURN_Q_OSCILLATE,
                                criteria=CriteriaSpec(
                                    true="the current round's diff reverses or undoes a change made in an earlier round",
                                    false="the current round's diff moves forward without reverting or undoing an earlier round's change",
                                ),
                            ),
                        ),
                        (
                            "fewer",
                            QuestionRoute(
                                instructions=CHURN_Q_FEWER,
                                criteria=CriteriaSpec(
                                    true="fewer problems remain in the current round or earlier problems were resolved",
                                    false="the number and severity of unresolved problems did not decrease from earlier rounds",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            (
                "quiet",
                RoleRoute(
                    role="quiet",
                    model=DEFAULT_MODEL,
                    status="active",
                    batch_limit=3,
                    max_latency_ms=5000,
                    calibrator=CalibratorSpec("identity"),
                    t_low=0.5,
                    t_high=0.5,
                    questions=(
                        (
                            "done",
                            QuestionRoute(
                                instructions=QUIET_Q_DONE,
                                criteria=CriteriaSpec(
                                    true="the agent's last message states its thread work is finished or handed over with nothing left to wait for or do",
                                    false="the agent's last message does not declare the thread finished and handed over",
                                ),
                            ),
                        ),
                        (
                            "wait",
                            QuestionRoute(
                                instructions=QUIET_Q_WAIT,
                                criteria=CriteriaSpec(
                                    true="the agent's last message says it is waiting for or holding until another agent, person, check, timer, or job",
                                    false="the agent's last message does not state that it is waiting or holding on anything",
                                ),
                            ),
                        ),
                        (
                            "handoff",
                            QuestionRoute(
                                instructions=QUIET_Q_HANDOFF,
                                criteria=CriteriaSpec(
                                    true="the awaited item is a reply, go-ahead, result, or lifted hold from another agent or thread rather than the owner or an automatic job",
                                    false="the awaited item is from the human owner, a timer, a job, a check, or not another agent/thread",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            (
                "triage",
                RoleRoute(
                    role="triage",
                    model=DEFAULT_MODEL,
                    status="active",
                    batch_limit=4,
                    max_latency_ms=5000,
                    calibrator=CalibratorSpec("identity"),
                    t_low=0.5,
                    t_high=0.5,
                    questions=(
                        (
                            "critical",
                            QuestionRoute(
                                instructions=TRIAGE_Q_CRITICAL,
                                criteria=CriteriaSpec(
                                    true="the watchdog signals show an active fault breaking agent work that requires immediate action",
                                    false="the watchdog signals do not show an active fault breaking agent work right now",
                                ),
                            ),
                        ),
                        (
                            "real",
                            QuestionRoute(
                                instructions=TRIAGE_Q_REAL,
                                criteria=CriteriaSpec(
                                    true="the watchdog signals indicate a real problem that warrants attention",
                                    false="the watchdog signals are harmless noise rather than a real problem",
                                ),
                            ),
                        ),
                        (
                            "model",
                            QuestionRoute(
                                instructions=TRIAGE_Q_MODEL,
                                criteria=CriteriaSpec(
                                    true="the signals are caused by a decision model being wrong, too weak, or unavailable",
                                    false="the signals stem from workflows, infrastructure, or the T3 server rather than a decision model",
                                ),
                            ),
                        ),
                        (
                            "checks",
                            QuestionRoute(
                                instructions=TRIAGE_Q_CHECKS,
                                criteria=CriteriaSpec(
                                    true="switching off all agent checks would stop the harm described by the watchdog signals",
                                    false="switching off all agent checks would not stop the underlying harm",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            (
                "intent",
                RoleRoute(
                    role="intent",
                    model=DEFAULT_MODEL,
                    status="active",
                    batch_limit=16,
                    max_latency_ms=5000,
                    calibrator=CalibratorSpec("identity"),
                    t_low=0.5,
                    t_high=0.5,
                    questions=(
                        (
                            "delivered",
                            QuestionRoute(
                                instructions=INTENT_RULE.question,
                                criteria=CriteriaSpec(
                                    true="an explicit ask, implicit ask, or owner idea was dropped without delivery or explicit deferral",
                                    false="all owner asks and ideas were delivered or explicitly deferred",
                                ),
                            ),
                        ),
                        (
                            "plan",
                            QuestionRoute(
                                instructions=INTENT_PLAN_QUESTION,
                                criteria=CriteriaSpec(
                                    true="the plan leaves out or contradicts a required deliverable or breaks a stated process rule",
                                    false="the plan covers the required deliverables without breaking stated rules",
                                ),
                            ),
                        ),
                        (
                            "requirement",
                            QuestionRoute(
                                instructions="Does the plan leave this requirement out, or go against it?",
                                criteria=CriteriaSpec(
                                    true="the plan omits or contradicts this requirement",
                                    false="the plan satisfies or does not violate this requirement",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
            (
                "claim-check",
                RoleRoute(
                    role="claim-check",
                    model=DEFAULT_MODEL,
                    status="active",
                    batch_limit=1,
                    max_latency_ms=5000,
                    calibrator=CalibratorSpec("identity"),
                    t_low=0.5,
                    t_high=0.5,
                    questions=(
                        (
                            "claim-check",
                            QuestionRoute(
                                instructions=CLAIM_CHECK_RULE.question,
                                criteria=CriteriaSpec(
                                    true="the claim is unsupported because the evidence is missing, unrelated, too weak, or contradicts it",
                                    false="the cited evidence directly supports the claim",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )


def to_rollback_config(config: RoutingConfig) -> RoutingConfig:
    """Return a copy of `config` with only the four batched roles set to batch_limit=1."""
    roles: List[Tuple[str, RoleRoute]] = []
    for name, route in config.roles:
        if name in BATCHED_ROLES:
            roles.append((name, replace(route, batch_limit=1)))
        else:
            roles.append((name, route))
    return RoutingConfig(schema_version=config.schema_version, roles=tuple(roles))


def serialize_routing_config(config: RoutingConfig) -> dict:
    """Convert `RoutingConfig` to a JSON-serializable dict matching schema v1."""
    roles_out: Dict[str, dict] = {}
    for name, route in config.roles:
        roles_out[name] = {
            "model": route.model,
            "status": route.status,
            "batch_limit": route.batch_limit,
            "max_latency_ms": route.max_latency_ms,
            "calibrator": {"type": route.calibrator.type},
            "t_low": route.t_low,
            "t_high": route.t_high,
            "questions": {
                qid: {
                    "instructions": q.instructions,
                    "criteria": {"true": q.criteria.true, "false": q.criteria.false},
                }
                for qid, q in route.questions
            },
        }
    return {"schema_version": config.schema_version, "roles": roles_out}


def calibrate_score(score: float, calibrator: CalibratorSpec) -> float:
    if calibrator.type != "identity":
        raise ValueError(f"routing: unsupported calibrator type {calibrator.type!r}")
    return float(score)


def score_is_positive(score: float, route: RoleRoute, *, strict_gt: bool = False) -> bool:
    calibrated = calibrate_score(score, route.calibrator)
    if strict_gt:
        return calibrated > route.t_high
    return calibrated >= route.t_high
