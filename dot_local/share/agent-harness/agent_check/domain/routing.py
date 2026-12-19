"""Pure System One routing schema, validation and calibration (zero I/O)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from agent_check.domain.models import (
    CHURN_Q_FEWER,
    CHURN_Q_OSCILLATE,
    CHURN_Q_REPEAT,
    CLAIM_CHECK_RULE,
    DEFAULT_MODEL,
    INTENT_PLAN_QUESTION,
    INTENT_RULE,
    MODEL_LIMITS,
    QUIET_Q_DONE,
    QUIET_Q_HANDOFF,
    QUIET_Q_WAIT,
    STOP_RULES,
    TRIAGE_Q_CHECKS,
    TRIAGE_Q_CRITICAL,
    TRIAGE_Q_MODEL,
    TRIAGE_Q_REAL,
    ModelLimits,
    QuestionSpec,
    validate_model,
)


SCHEMA_VERSION = 1
REQUIRED_ROLES: Tuple[str, ...] = ("stop", "churn", "quiet", "triage", "intent", "claim-check")
SERIAL_ROLLBACK_ROLES: Tuple[str, ...] = ("stop", "churn", "quiet", "triage")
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

    def question_spec(self, qid: str, *, spec_id: Optional[str] = None) -> QuestionSpec:
        q = self.question(qid)
        return QuestionSpec(
            id=spec_id or qid,
            instructions=q.instructions,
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
    model_limit_overrides: Tuple[Tuple[str, ModelLimits], ...] = ()
    has_model_limits: bool = False

    def role_map(self) -> Dict[str, RoleRoute]:
        return dict(self.roles)

    def role(self, name: str) -> RoleRoute:
        rmap = self.role_map()
        if name not in rmap:
            raise ValueError(f"routing config missing role {name!r}")
        return rmap[name]

    def model_limits_map(self) -> Dict[str, ModelLimits]:
        return {**MODEL_LIMITS, **dict(self.model_limit_overrides)}

    def limits_for(self, model: str) -> ModelLimits:
        validate_model(model)
        lmap = self.model_limits_map()
        if model not in lmap:
            raise ValueError(f"routing config missing model limits for {model!r}")
        return lmap[model]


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
    if not 0.0 <= val <= 1.0:
        raise ValueError(f"routing: {label} must be a finite number in [0, 1]")
    return float(val)


def _parse_model_limits_overrides(raw: object) -> Tuple[Tuple[str, ModelLimits], ...]:
    if not isinstance(raw, dict):
        raise ValueError("routing: model_limits must be an object")
    limit_keys = {"max_input_tokens", "max_input_bytes"}
    overrides: Dict[str, ModelLimits] = {}
    for model_id, entry in raw.items():
        if not isinstance(model_id, str):
            raise ValueError("routing: model_limits keys must be model ID strings")
        validate_model(model_id)
        if not isinstance(entry, dict) or set(entry.keys()) != limit_keys:
            raise ValueError(f"routing: model_limits.{model_id} must contain exact keys max_input_tokens and max_input_bytes")
        capacity = MODEL_LIMITS[model_id]
        max_tokens = _require_int_in_range(entry["max_input_tokens"], f"model_limits.{model_id}.max_input_tokens", 1, capacity.max_input_tokens)
        max_bytes = _require_int_in_range(entry["max_input_bytes"], f"model_limits.{model_id}.max_input_bytes", 1, capacity.max_input_bytes)
        overrides[model_id] = ModelLimits(max_input_tokens=max_tokens, max_input_bytes=max_bytes)
    return tuple((m, overrides[m]) for m in raw.keys())


def parse_routing_config(raw: object) -> RoutingConfig:
    """Validate and parse a System One v1 routing document."""
    if not isinstance(raw, dict):
        raise ValueError("routing: config must be a JSON object")
    required_top = {"schema_version", "roles"}
    allowed_top = {"schema_version", "roles", "model_limits"}
    keys = set(raw.keys())
    if not required_top.issubset(keys) or not keys.issubset(allowed_top):
        raise ValueError("routing: config must contain schema_version, roles, and optional model_limits")
    if type(raw.get("schema_version")) is not int or raw.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"routing: schema_version must be {SCHEMA_VERSION}")
    has_model_limits = "model_limits" in raw
    overrides = _parse_model_limits_overrides(raw["model_limits"]) if has_model_limits else ()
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
    return RoutingConfig(
        schema_version=SCHEMA_VERSION,
        roles=tuple(parsed_roles),
        model_limit_overrides=overrides,
        has_model_limits=has_model_limits,
    )


def default_routing_config() -> RoutingConfig:
    """Built-in v1 routes for installations without an editable config."""
    def question(instructions: str, yes: str, no: str) -> QuestionRoute:
        return QuestionRoute(instructions, CriteriaSpec(yes, no))

    def role(name: str, limit: int, questions: Dict[str, QuestionRoute]) -> Tuple[str, RoleRoute]:
        return name, RoleRoute(
            role=name, model=DEFAULT_MODEL, status="active", batch_limit=limit,
            max_latency_ms=8000 if name == "stop" else 5000,
            calibrator=CalibratorSpec(), t_low=0.5, t_high=0.5,
            questions=tuple(questions.items()),
        )

    return RoutingConfig(SCHEMA_VERSION, (
        role("stop", 4, {
            "unverified-assertion": question(STOP_RULES["unverified-assertion"].question,
                "the reply asserts a factual claim about a tool, system, or codebase capability without checking or citing a real source or run",
                "factual capability claims are backed by a checked source or run, or no such unverified claim is made"),
            "quantitative-show-work": question(STOP_RULES["quantitative-show-work"].question,
                "the reply states a quantitative count, saving, or metric without showing its source data, formula, or assumptions",
                "every quantitative figure shows its source, formula, or assumptions, or no unsupported metric is stated"),
            "unlinked-report": question(STOP_RULES["unlinked-report"].question,
                "the reply delivers a multi-metric audit, report, or design for the owner without linking a published shartifacts URL",
                "the reply links a published shartifacts URL or does not deliver a multi-metric audit, report, or design"),
            "unvouched-artifact": question(STOP_RULES["unvouched-artifact"].question,
                "the reply hands off a newly created plan, intent, audit, report, or design doc to the owner for sign-off or review",
                "the reply is a short answer or routine code rather than handing off a newly created sign-off or review document"),
        }),
        role("churn", 3, {
            "repeat": question(CHURN_Q_REPEAT,
                "the current round's findings substantially repeat findings already raised in an earlier round",
                "the current round's findings are new or distinct rather than repeating earlier findings"),
            "oscillate": question(CHURN_Q_OSCILLATE,
                "the current round's diff reverses or undoes a change made in an earlier round",
                "the current round's diff moves forward without reverting or undoing an earlier round's change"),
            "fewer": question(CHURN_Q_FEWER,
                "fewer problems remain in the current round or earlier problems were resolved",
                "the number and severity of unresolved problems did not decrease from earlier rounds"),
        }),
        role("quiet", 3, {
            "done": question(QUIET_Q_DONE,
                "the agent's last message states its thread work is finished or handed over with nothing left to wait for or do",
                "the agent's last message does not declare the thread finished and handed over"),
            "wait": question(QUIET_Q_WAIT,
                "the agent's last message says it is waiting for or holding until another agent, person, check, timer, or job",
                "the agent's last message does not state that it is waiting or holding on anything"),
            "handoff": question(QUIET_Q_HANDOFF,
                "the awaited item is a reply, go-ahead, result, or lifted hold from another agent or thread rather than the owner or an automatic job",
                "the awaited item is from the human owner, a timer, a job, a check, or not another agent/thread"),
        }),
        role("triage", 4, {
            "critical": question(TRIAGE_Q_CRITICAL,
                "the watchdog signals show an active fault breaking agent work that requires immediate action",
                "the watchdog signals do not show an active fault breaking agent work right now"),
            "real": question(TRIAGE_Q_REAL,
                "the watchdog signals indicate a real problem that warrants attention",
                "the watchdog signals are harmless noise rather than a real problem"),
            "model": question(TRIAGE_Q_MODEL,
                "the signals are caused by a decision model being wrong, too weak, or unavailable",
                "the signals stem from workflows, infrastructure, or the T3 server rather than a decision model"),
            "checks": question(TRIAGE_Q_CHECKS,
                "switching off all agent checks would stop the harm described by the watchdog signals",
                "switching off all agent checks would not stop the underlying harm"),
        }),
        role("intent", 16, {
            "delivered": question(INTENT_RULE.question,
                "an explicit ask, implicit ask, or owner idea was dropped without delivery or explicit deferral",
                "all owner asks and ideas were delivered or explicitly deferred"),
            "plan": question(INTENT_PLAN_QUESTION,
                "the plan leaves out or contradicts a required deliverable or breaks a stated process rule",
                "the plan covers the required deliverables without breaking stated rules"),
            "requirement": question("Does the plan leave this requirement out, or go against it?",
                "the plan omits or contradicts this requirement",
                "the plan satisfies or does not violate this requirement"),
        }),
        role("claim-check", 1, {
            "claim-check": question(CLAIM_CHECK_RULE.question,
                "the claim is unsupported because the evidence is missing, unrelated, too weak, or contradicts it",
                "the cited evidence directly supports the claim"),
        }),
    ))


def calibrate_score(score: float, calibrator: CalibratorSpec) -> float:
    if calibrator.type != "identity":
        raise ValueError(f"routing: unsupported calibrator type {calibrator.type!r}")
    return float(score)


def score_is_positive(score: float, route: RoleRoute, *, strict_gt: bool = False) -> bool:
    calibrated = calibrate_score(score, route.calibrator)
    if strict_gt:
        return calibrated > route.t_high
    return calibrated >= route.t_high


def routing_config_to_dict(config: RoutingConfig) -> Dict[str, object]:
    """Serialize a validated RoutingConfig back to canonical System One v1 JSON shape."""
    out: Dict[str, object] = {"schema_version": config.schema_version}
    if config.has_model_limits:
        out["model_limits"] = {
            model_id: {
                "max_input_tokens": lim.max_input_tokens,
                "max_input_bytes": lim.max_input_bytes,
            }
            for model_id, lim in config.model_limit_overrides
        }
    out["roles"] = {
        role_name: {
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
                    "criteria": {
                        "true": q.criteria.true,
                        "false": q.criteria.false,
                    },
                }
                for qid, q in route.questions
            },
        }
        for role_name, route in config.roles
    }
    return out


def with_serial_rollback_limits(config: RoutingConfig) -> RoutingConfig:
    """Return a validated copy with only stop/churn/quiet/triage batch_limit set to 1."""
    raw = routing_config_to_dict(config)
    roles = raw["roles"]
    assert isinstance(roles, dict)
    for role_name in SERIAL_ROLLBACK_ROLES:
        role_obj = roles[role_name]
        assert isinstance(role_obj, dict)
        role_obj["batch_limit"] = 1
    return parse_routing_config(raw)
