#!/usr/bin/env python3
"""Internal System One grader (`grade`) and benchmark runner (`bench`) owned by agent-cases."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

HARNESS_DIR = Path(__file__).resolve().parents[1]
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

from agent_check.adapters.openrouter import (  # noqa: E402
    DEFAULT_DEADLINE_S,
    DEFAULT_TIMEOUT_S,
    STOP_TIMEOUT_S,
    OpenRouterDecisionAdapter,
    RetryingClassifier,
)
from agent_check.adapters.storage import (  # noqa: E402
    FileStateAdapter,
    JsonlLogAdapter,
    default_routing_path,
    load_routing_config,
)
from agent_check.domain.models import (  # noqa: E402
    ALL_RULES,
    CLAIM_CHECK_RULE,
    APPROVED_MODELS,
    CheckMode,
    DEFAULT_MODEL,
    INTENT_RULE,
    OverLimitError,
    RuleSpec,
    STOP_RULES,
    stop_claims,
    stop_skip,
    validate_model,
)
from agent_check.domain.routing import (  # noqa: E402
    CalibratorSpec,
    CriteriaSpec,
    QuestionRoute,
    RoleRoute,
    default_routing_config,
    role_for_rule,
    score_is_positive,
)
from agent_check.usecases.engine import (  # noqa: E402
    BatchUsage,
    ClassifierPort,
    LogPort,
    StatePort,
    scrub_secrets,
)

MIN_GOLD_POSITIVES = 40
MIN_GOLD_NEGATIVES = 40
MIN_PRECISION = 0.90
MIN_RECALL = 0.90
BENCH_KINDS: Tuple[str, ...] = ("delivered", "plan")

CLAIM_CHECK_CRITERIA_TRUE = "the claim is unsupported because the evidence is missing, unrelated, too weak, or contradicts it"
CLAIM_CHECK_CRITERIA_FALSE = "the cited evidence directly supports the claim"
CLAIM_CHECK_REFUSAL_GUIDANCE = "The cited evidence does not support the claim. Supply a matching source or narrow the claim to what it proves."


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
    promoted: bool = False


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


def default_claim_route(model: str = DEFAULT_MODEL) -> RoleRoute:
    return RoleRoute(
        role="claim-check",
        model=model,
        status="active",
        batch_limit=1,
        max_latency_ms=int(DEFAULT_TIMEOUT_S * 1000),
        calibrator=CalibratorSpec(type="identity"),
        t_low=0.5,
        t_high=0.5,
        questions=(
            (
                "claim-check",
                QuestionRoute(
                    instructions=CLAIM_CHECK_RULE.question,
                    criteria=CriteriaSpec(true=CLAIM_CHECK_CRITERIA_TRUE, false=CLAIM_CHECK_CRITERIA_FALSE),
                ),
            ),
        ),
    )


def load_claim_route(routing_path: Optional[Path] = None) -> RoleRoute:
    """Read the optional `claim-check` role directly from system1-routing.json, falling back to default."""
    path = routing_path or default_routing_path()
    if not path.exists() and not path.is_symlink():
        return default_claim_route()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid routing file {path}: {exc}") from exc
    roles = raw.get("roles") if isinstance(raw, dict) else None
    if not isinstance(roles, dict) or "claim-check" not in roles:
        return default_claim_route()
    r_raw = roles["claim-check"]
    if not isinstance(r_raw, dict):
        raise ValueError("routing: roles.claim-check must be an object")
    fallback = default_claim_route()
    enabled = r_raw.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("routing: roles.claim-check.enabled must be a boolean")
    raw_status = r_raw.get("status")
    if raw_status is not None and raw_status not in ("active", "disabled"):
        raise ValueError("routing: roles.claim-check.status must be active or disabled")
    if enabled is False or raw_status == "disabled":
        status = "disabled"
    else:
        status = raw_status or fallback.status
    model = r_raw.get("model", fallback.model)
    if not isinstance(model, str):
        raise ValueError("routing: roles.claim-check.model must be a string")
    validate_model(model)
    batch_limit = r_raw.get("batch_limit", fallback.batch_limit)
    if type(batch_limit) is not int or batch_limit < 1 or batch_limit > 16:
        raise ValueError("routing: roles.claim-check.batch_limit must be an integer [1, 16]")
    max_latency_ms = r_raw.get("max_latency_ms", fallback.max_latency_ms)
    if type(max_latency_ms) is not int or max_latency_ms < 1:
        raise ValueError("routing: roles.claim-check.max_latency_ms must be an integer >= 1")
    cal_raw = r_raw.get("calibrator", {"type": "identity"})
    if not isinstance(cal_raw, dict) or cal_raw != {"type": "identity"}:
        raise ValueError('routing: roles.claim-check.calibrator must be {"type": "identity"}')
    t_low = r_raw.get("t_low", fallback.t_low)
    t_high = r_raw.get("t_high", fallback.t_high)
    if isinstance(t_low, bool) or not isinstance(t_low, (int, float)) or not 0.0 <= t_low <= 1.0:
        raise ValueError("routing: roles.claim-check.t_low must be a finite number in [0, 1]")
    if isinstance(t_high, bool) or not isinstance(t_high, (int, float)) or not 0.0 <= t_high <= 1.0:
        raise ValueError("routing: roles.claim-check.t_high must be a finite number in [0, 1]")
    if t_low > t_high:
        raise ValueError(f"routing: roles.claim-check.t_low ({t_low}) must be <= t_high ({t_high})")
    default_q = fallback.question("claim-check")
    q_raw = r_raw.get("questions")
    if q_raw is None:
        q_route = default_q
    else:
        if not isinstance(q_raw, dict) or "claim-check" not in q_raw or not isinstance(q_raw["claim-check"], dict):
            raise ValueError("routing: roles.claim-check.questions must contain claim-check object")
        q_item = q_raw["claim-check"]
        instr = q_item.get("instructions", default_q.instructions)
        if not isinstance(instr, str) or not instr.strip():
            raise ValueError("routing: roles.claim-check.questions.claim-check.instructions must be a non-empty string")
        crit = q_item.get("criteria")
        if crit is None:
            c_spec = default_q.criteria
        else:
            if not isinstance(crit, dict) or set(crit.keys()) != {"true", "false"}:
                raise ValueError("routing: roles.claim-check.questions.claim-check.criteria must have true and false")
            c_true, c_false = crit["true"], crit["false"]
            if not isinstance(c_true, str) or not c_true.strip() or not isinstance(c_false, str) or not c_false.strip():
                raise ValueError("routing: roles.claim-check.questions.claim-check.criteria values must be non-empty strings")
            if c_true.strip() == c_false.strip():
                raise ValueError("routing: roles.claim-check.questions.claim-check.criteria true and false must be contrastive")
            c_spec = CriteriaSpec(true=c_true, false=c_false)
        q_route = QuestionRoute(instructions=instr, criteria=c_spec)
    return RoleRoute(
        role="claim-check",
        model=model,
        status=status,
        batch_limit=batch_limit,
        max_latency_ms=max_latency_ms,
        calibrator=CalibratorSpec(type="identity"),
        t_low=float(t_low),
        t_high=float(t_high),
        questions=(("claim-check", q_route),),
    )


def run_grade(
    *,
    claim: str,
    evidence: str,
    model: str,
    session: Optional[str],
    classifier: Optional[ClassifierPort],
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    route: Optional[RoleRoute] = None,
    mode: Optional[CheckMode] = None,
    state: Optional[StatePort] = None,
) -> Tuple[int, str, str]:
    """Grade whether EVIDENCE supports CLAIM. Returns (exit_code, outcome, message)."""
    validate_model(model)
    active_route = route or default_claim_route(model)
    effective_mode = mode if mode is not None else CLAIM_CHECK_RULE.default_mode
    if not claim.strip():
        raise ValueError("grade: claim is empty")
    if effective_mode == CheckMode.OFF or active_route.status != "active":
        log.record_action(
            action_id=new_id(),
            utc=now_utc(),
            action="claim-check",
            rule=CLAIM_CHECK_RULE.name,
            playbook_id=CLAIM_CHECK_RULE.playbook_id,
            model=model,
            mode=CheckMode.OFF.value,
            outcome="skipped-off",
            confidence=None,
            duration_ms=0,
            session=session,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            attempts=0,
            retries=0,
        )
        return 0, "skipped-off", ""
    assert classifier is not None
    combined = f"CLAIM:\n{claim}\n\nEVIDENCE:\n{evidence if evidence.strip() else '(none provided)'}"
    q_spec = active_route.question_spec("claim-check", spec_id="q1")
    action_id = new_id()
    t0 = now_ms()
    utc = now_utc()
    try:
        verdict = classifier.classify(model, q_spec, combined)
    except OverLimitError as exc:
        err = scrub_secrets(str(exc))[:240]
        log.record_action(
            action_id=action_id,
            utc=utc,
            action="claim-check",
            rule=CLAIM_CHECK_RULE.name,
            playbook_id=CLAIM_CHECK_RULE.playbook_id,
            model=model,
            mode=effective_mode.value,
            outcome="over-limit",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=err,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            attempts=0,
            retries=0,
        )
        return 0, "over-limit", err
    except Exception as exc:
        err = scrub_secrets(str(exc))[:240]
        ev = BatchUsage()
        ev.absorb(exc, classifier)
        log.record_action(
            action_id=action_id,
            utc=utc,
            action="claim-check",
            rule=CLAIM_CHECK_RULE.name,
            playbook_id=CLAIM_CHECK_RULE.playbook_id,
            model=model,
            mode=effective_mode.value,
            outcome="error-let-through",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=err,
            **ev.log_kwargs(),
        )
        return 0, "error-let-through", err

    dur = now_ms() - t0
    ev = BatchUsage()
    ev.absorb(verdict, classifier)
    flagged = score_is_positive(verdict.confidence, active_route)
    if not flagged:
        log.record_action(
            action_id=action_id,
            utc=utc,
            action="claim-check",
            rule=CLAIM_CHECK_RULE.name,
            playbook_id=CLAIM_CHECK_RULE.playbook_id,
            model=verdict.model,
            mode=effective_mode.value,
            outcome="pass",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **ev.log_kwargs(),
        )
        return 0, "pass", ""

    if effective_mode == CheckMode.COUNT:
        log.record_action(
            action_id=action_id,
            utc=utc,
            action="claim-check",
            rule=CLAIM_CHECK_RULE.name,
            playbook_id=CLAIM_CHECK_RULE.playbook_id,
            model=verdict.model,
            mode=effective_mode.value,
            outcome="counted",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **ev.log_kwargs(),
        )
        return 0, "counted", ""

    turn_key = hashlib.sha256(f"{claim}\0{evidence}".encode("utf-8")).hexdigest()[:12]
    refusal_key = f"{session or 'default'}:{CLAIM_CHECK_RULE.name}:{turn_key}"
    if effective_mode == CheckMode.ONCE and state is not None and state.has_seen_refusal(refusal_key):
        log.record_action(
            action_id=action_id,
            utc=utc,
            action="claim-check",
            rule=CLAIM_CHECK_RULE.name,
            playbook_id=CLAIM_CHECK_RULE.playbook_id,
            model=verdict.model,
            mode=effective_mode.value,
            outcome="let-through",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **ev.log_kwargs(),
        )
        return 0, "let-through", ""

    if effective_mode == CheckMode.ONCE and state is not None:
        state.mark_refusal_seen(refusal_key)

    reason = (
        f"agent-check [{CLAIM_CHECK_RULE.name} / playbook:{CLAIM_CHECK_RULE.playbook_id}]: "
        f"{CLAIM_CHECK_REFUSAL_GUIDANCE} (confidence={verdict.confidence:.2f}, model={verdict.model})"
    )
    log.record_action(
        action_id=action_id,
        utc=utc,
        action="claim-check",
        rule=CLAIM_CHECK_RULE.name,
        playbook_id=CLAIM_CHECK_RULE.playbook_id,
        model=verdict.model,
        mode=effective_mode.value,
        outcome="refused",
        confidence=verdict.confidence,
        duration_ms=dur,
        session=session,
        **ev.log_kwargs(),
    )
    log.record_refusal(
        utc=utc,
        rule=f"{CLAIM_CHECK_RULE.name}:{CLAIM_CHECK_RULE.playbook_id}",
        reason=reason,
        exit_code=2,
        session=session,
    )
    return 2, "refused", reason


def run_bench(
    *,
    rule: str,
    model: str,
    samples: Sequence[Tuple[str, bool]],
    promote: bool,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    session: Optional[str],
    kind: str = "delivered",
    route: Optional[RoleRoute] = None,
) -> BenchResult:
    validate_model(model)
    benchable: Dict[str, RuleSpec] = {**ALL_RULES, CLAIM_CHECK_RULE.name: CLAIM_CHECK_RULE}
    if rule not in benchable:
        raise ValueError(f"unknown rule: {rule!r}")
    if kind not in BENCH_KINDS:
        raise ValueError(f"unknown bench kind: {kind!r} (expected one of {', '.join(BENCH_KINDS)})")
    if kind == "plan" and rule != INTENT_RULE.name:
        raise ValueError(f"--kind plan applies only to the {INTENT_RULE.name} rule, not {rule!r}")
    if rule == CLAIM_CHECK_RULE.name:
        active_route = (route or default_claim_route(model)).require_active()
        qid = CLAIM_CHECK_RULE.name
    else:
        active_route = (route or default_routing_config().role(role_for_rule(rule))).require_active()
        qid = rule if rule in STOP_RULES else ("plan" if kind == "plan" else "delivered")
    spec = benchable[rule]
    q_spec = active_route.question_spec(qid, spec_id="q1")
    strict_gt = kind == "plan"
    tag: Dict[str, object] = {"kind": "plan"} if kind == "plan" else {}
    t0 = now_ms()
    pairs: List[Tuple[bool, bool]] = []
    usage = BatchUsage()
    try:
        for text, expected in samples:
            if rule in STOP_RULES and stop_skip(rule, stop_claims(text)):
                pairs.append((expected, False))
                continue
            verdict = classifier.classify(model, q_spec, text)
            usage.absorb(verdict, classifier)
            pairs.append((expected, score_is_positive(verdict.confidence, active_route, strict_gt=strict_gt)))
    except Exception as exc:
        usage.absorb(exc, classifier)
        err = scrub_secrets(str(exc))[:240]
        log.record_action(
            action_id=new_id(),
            utc=now_utc(),
            action="bench",
            rule=rule,
            playbook_id=spec.playbook_id,
            model=model,
            mode=state.get_mode(rule, spec.default_mode).value,
            outcome="error",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=err,
            **usage.log_kwargs(),
            **tag,
        )
        raise RuntimeError(err) from exc

    res = evaluate_bench(rule=rule, model=model, pairs=pairs)
    if promote and res.eligible:
        try:
            state.set_mode(rule, CheckMode.ONCE)
        except OSError as exc:
            log.record_action(action_id=new_id(), utc=now_utc(), action="bench", rule=rule,
                              playbook_id=spec.playbook_id, model=model, mode=state.get_mode(rule, spec.default_mode).value,
                              outcome="error", confidence=res.precision, duration_ms=now_ms() - t0, session=session,
                              error="promotion unavailable", **usage.log_kwargs(), **tag)
            raise RuntimeError("promotion unavailable: could not save the mode") from exc
        res = replace(res, promoted=True)
    log.record_action(
        action_id=new_id(),
        utc=now_utc(),
        action="bench",
        rule=rule,
        playbook_id=spec.playbook_id,
        model=model,
        mode=CheckMode.ONCE.value if res.promoted else state.get_mode(rule, spec.default_mode).value,
        outcome="promoted" if res.promoted else ("eligible" if res.eligible else "not-eligible"),
        confidence=res.precision,
        duration_ms=now_ms() - t0,
        session=session,
        **usage.log_kwargs(),
        **tag,
    )
    return res


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _ms_now() -> int:
    return int(time.monotonic() * 1000)


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _session_id() -> Optional[str]:
    for key in ("T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        val = os.environ.get(key)
        if val:
            return val
    return None


def _resolve_timeout(arg_timeout: Optional[float], default_ms: int) -> float:
    val = (default_ms / 1000.0) if arg_timeout is None else arg_timeout
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
        raise ValueError("--timeout must be a positive finite number")
    return float(val)


def _load_gold_jsonl(path: Path) -> List[Tuple[str, bool]]:
    samples: List[Tuple[str, bool]] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if not isinstance(obj, dict) or not isinstance(obj.get("text"), str) or not isinstance(obj.get("expected"), bool):
            raise ValueError(f"invalid gold row at line {lineno}")
        samples.append((obj["text"], obj["expected"]))
    return samples


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-cases-system1", description="System One grading and gold-set benchmarking for agent-cases.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-key", help="Check access to the grading key without sending a request.")
    p_grade = sub.add_parser("grade", help="Grade whether EVIDENCE supports CLAIM using the System One tests key.")
    p_grade.add_argument("--claim-file", type=Path, required=True)
    p_grade.add_argument("--evidence-file", type=Path, required=True)
    p_grade.add_argument("--model", default=None, help=f"Approved model (default {DEFAULT_MODEL}).")
    p_grade.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds (default {DEFAULT_TIMEOUT_S:g}).")

    p_bench = sub.add_parser("bench", help="Evaluate a rule against a >=40y/40n gold set (>=90%% precision and >=90%% recall).")
    p_bench.add_argument("--rule", required=True, help="Rule name to benchmark.")
    p_bench.add_argument("--gold", type=Path, required=True, help="JSONL gold set file.")
    p_bench.add_argument("--model", default=None, help=f"Approved model (default from routing; {', '.join(APPROVED_MODELS)}).")
    p_bench.add_argument("--promote", action="store_true", help="Promote rule to 'once' if eligible.")
    p_bench.add_argument("--timeout", type=float, default=None, help=f"HTTP timeout seconds for one attempt (default {STOP_TIMEOUT_S:g}).")
    p_bench.add_argument("--kind", choices=BENCH_KINDS, default="delivered", help="plan: bench intent-preservation with the plan question.")
    p_bench.add_argument("--deadline", type=float, default=DEFAULT_DEADLINE_S, help=f"Wall-clock seconds per question (default {DEFAULT_DEADLINE_S:g}).")
    return p


def main(
    argv: Optional[List[str]] = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    transport: Optional[Callable] = None,
    key_lookup: Optional[Callable[[bool], str]] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state = FileStateAdapter()
    log = JsonlLogAdapter()
    session = _session_id()
    try:
        routing_cfg = load_routing_config()
        adapter_options: dict = {"experiment": True}
        if routing_cfg.has_model_limits:
            adapter_options["model_limits"] = routing_cfg.model_limits_map()

        if args.cmd == "check-key":
            adapter = OpenRouterDecisionAdapter(key_lookup=key_lookup, **adapter_options)
            return 0 if adapter.api_key else 3

        if args.cmd == "grade":
            route = load_claim_route()
            saved_mode = state.get_mode(CLAIM_CHECK_RULE.name, CLAIM_CHECK_RULE.default_mode)
            model = validate_model(args.model if args.model is not None else route.model)
            timeout = _resolve_timeout(args.timeout, route.max_latency_ms)
            try:
                claim = args.claim_file.read_text(encoding="utf-8")
                evidence = args.evidence_file.read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(f"grade: cannot read input file: {exc}") from exc
            classifier = (
                None
                if (saved_mode == CheckMode.OFF or route.status != "active")
                else OpenRouterDecisionAdapter(timeout_s=timeout, transport=transport, key_lookup=key_lookup, **adapter_options)
            )
            exit_code, outcome, message = run_grade(
                claim=claim,
                evidence=evidence,
                model=model,
                session=session,
                classifier=classifier,
                log=log,
                now_utc=_utc_now,
                now_ms=_ms_now,
                new_id=_new_id,
                route=route,
                mode=saved_mode,
                state=state,
            )
            if exit_code != 0:
                print(message, file=sys.stderr)
                return exit_code
            print(f"claim-check: {outcome}")
            return 0

        if args.cmd == "bench":
            if args.rule == CLAIM_CHECK_RULE.name:
                route = load_claim_route().require_active()
            else:
                route = routing_cfg.role(role_for_rule(args.rule)).require_active()
            model = validate_model(args.model if args.model is not None else route.model)
            timeout = _resolve_timeout(args.timeout, route.max_latency_ms)
            samples = _load_gold_jsonl(args.gold)
            classifier = RetryingClassifier(
                OpenRouterDecisionAdapter(timeout_s=timeout, transport=transport, key_lookup=key_lookup, **adapter_options),
                timeout_s=timeout,
                deadline_s=args.deadline,
                clock=clock,
            )
            res = run_bench(
                rule=args.rule,
                model=model,
                samples=samples,
                promote=args.promote,
                classifier=classifier,
                state=state,
                log=log,
                now_utc=_utc_now,
                now_ms=_ms_now,
                new_id=_new_id,
                session=session,
                kind=args.kind,
                route=route,
            )
            promotion = "once" if res.promoted else "unavailable" if args.promote else "not-requested"
            status = "ELIGIBLE" if res.eligible else "NOT_ELIGIBLE"
            print(
                f"{status} rule={res.rule} model={res.model} "
                f"pos={res.positives} neg={res.negatives} "
                f"tp={res.true_positives} fp={res.false_positives} fn={res.false_negatives} "
                f"precision={res.precision:.3f} recall={res.recall:.3f} ({res.reason}) promoted={promotion}"
            )
            return 0 if res.eligible else 2
    except RuntimeError as exc:
        print(f"agent-cases: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        log.record_action(
            action_id=_new_id(),
            utc=_utc_now(),
            action="claim-check" if args.cmd == "grade" else args.cmd,
            rule="",
            playbook_id="",
            model=getattr(args, "model", None) or "",
            mode="",
            outcome="invalid-arg",
            confidence=None,
            duration_ms=0,
            session=session,
            error=str(exc)[:240],
        )
        print(f"agent-cases: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
