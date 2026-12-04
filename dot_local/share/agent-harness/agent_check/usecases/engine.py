"""Use cases for agent-check: pure orchestration over ports (zero I/O imports)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Protocol, Sequence, Tuple

from agent_check.domain.models import (
    ALL_RULES,
    BenchResult,
    CheckMode,
    DecisionVerdict,
    INTENT_RULE,
    RuleSpec,
    STOP_RULES,
    CLAIM_CHECK_RULE,
    evaluate_bench,
    validate_model,
)

SECRET_RE = re.compile(
    r"(sk-or-v1-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|op://[^\s\"']+)"
)


def scrub_secrets(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


class ClassifierPort(Protocol):
    def classify(self, model: str, question: str, text: str) -> DecisionVerdict:
        ...


class StatePort(Protocol):
    def get_mode(self, rule: str, default: CheckMode) -> CheckMode:
        ...

    def set_mode(self, rule: str, mode: CheckMode) -> None:
        ...

    def clear_mode(self, rule: str) -> None:
        """Forget any saved mode for `rule` (and the one saved under its old name), so its code default applies again."""
        ...

    def all_modes(self) -> Dict[str, CheckMode]:
        ...

    def has_seen_refusal(self, key: str) -> bool:
        ...

    def mark_refusal_seen(self, key: str) -> None:
        ...


class LogPort(Protocol):
    def record_action(
        self,
        *,
        action_id: str,
        utc: str,
        action: str,
        rule: str,
        playbook_id: str,
        model: str,
        mode: str,
        outcome: str,
        confidence: Optional[float],
        duration_ms: int,
        session: Optional[str],
        error: Optional[str] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        ...

    def record_refusal(
        self,
        *,
        utc: str,
        rule: str,
        reason: str,
        exit_code: int,
        session: Optional[str],
    ) -> None:
        ...


@dataclass(frozen=True)
class CheckOutcome:
    exit_code: int
    rule: str
    playbook_id: str
    outcome: str
    message: str


def _evaluate_rule(
    *,
    spec: RuleSpec,
    text: str,
    model: str,
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
    action_name: str,
) -> CheckOutcome:
    mode = state.get_mode(spec.name, spec.default_mode)
    action_id = new_id()
    t0 = now_ms()
    utc = now_utc()

    if mode == CheckMode.OFF:
        log.record_action(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome="skipped-off",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "skipped-off", "")

    try:
        verdict = classifier.classify(model, spec.question, text)
    except Exception as exc:
        err = scrub_secrets(str(exc))[:240]
        log.record_action(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=model,
            mode=mode.value,
            outcome="error-let-through",
            confidence=None,
            duration_ms=now_ms() - t0,
            session=session,
            error=err,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "error-let-through", "")

    dur = now_ms() - t0
    usage_kw = {
        "input_tokens": verdict.input_tokens,
        "output_tokens": verdict.output_tokens,
        "cost_usd": verdict.cost_usd,
    }
    if not verdict.positive:
        log.record_action(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=verdict.model,
            mode=mode.value,
            outcome="pass",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "pass", "")

    if mode == CheckMode.COUNT:
        log.record_action(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=verdict.model,
            mode=mode.value,
            outcome="counted",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "counted", "")

    refusal_key = f"{session or 'default'}:{spec.name}:{turn_key}"
    if mode == CheckMode.ONCE and state.has_seen_refusal(refusal_key):
        log.record_action(
            action_id=action_id,
            utc=utc,
            action=action_name,
            rule=spec.name,
            playbook_id=spec.playbook_id,
            model=verdict.model,
            mode=mode.value,
            outcome="let-through",
            confidence=verdict.confidence,
            duration_ms=dur,
            session=session,
            **usage_kw,
        )
        return CheckOutcome(0, spec.name, spec.playbook_id, "let-through", "")

    if mode == CheckMode.ONCE:
        state.mark_refusal_seen(refusal_key)

    reason = (
        f"agent-check [{spec.name} / playbook:{spec.playbook_id}]: "
        f"flagged (confidence={verdict.confidence:.2f}, model={verdict.model}); "
        f"disable with `agent-check mode {spec.name} off`"
    )
    log.record_action(
        action_id=action_id,
        utc=utc,
        action=action_name,
        rule=spec.name,
        playbook_id=spec.playbook_id,
        model=verdict.model,
        mode=mode.value,
        outcome="refused",
        confidence=verdict.confidence,
        duration_ms=dur,
        session=session,
        **usage_kw,
    )
    log.record_refusal(
        utc=utc,
        rule=f"{spec.name}:{spec.playbook_id}",
        reason=reason,
        exit_code=2,
        session=session,
    )
    return CheckOutcome(2, spec.name, spec.playbook_id, "refused", reason)


def run_stop_check(
    *,
    message_text: str,
    model: str,
    rules: Optional[Sequence[str]],
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
) -> List[CheckOutcome]:
    validate_model(model)
    target_names = list(rules) if rules else list(STOP_RULES.keys())
    outcomes: List[CheckOutcome] = []
    for name in target_names:
        if name not in STOP_RULES:
            raise ValueError(f"unknown stop rule: {name!r}")
        outcome = _evaluate_rule(
            spec=STOP_RULES[name],
            text=message_text,
            model=model,
            session=session,
            turn_key=turn_key,
            classifier=classifier,
            state=state,
            log=log,
            now_utc=now_utc,
            now_ms=now_ms,
            new_id=new_id,
            action_name="stop",
        )
        outcomes.append(outcome)
        if outcome.outcome == "error-let-through":
            # Short-circuit remaining stop rules during an OpenRouter outage so turn-end stalls at most once.
            break
    return outcomes


def run_intent_check(
    *,
    owner_messages: str,
    asks_text: str,
    diff_stat: str,
    model: str,
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
) -> CheckOutcome:
    validate_model(model)
    combined = (
        f"OWNER MESSAGES:\n{owner_messages}\n\n"
        f"ASKS / INTENT CHECKLIST:\n{asks_text}\n\n"
        f"DELIVERED DIFF STAT:\n{diff_stat}"
    )
    return _evaluate_rule(
        spec=INTENT_RULE,
        text=combined,
        model=model,
        session=session,
        turn_key=turn_key,
        classifier=classifier,
        state=state,
        log=log,
        now_utc=now_utc,
        now_ms=now_ms,
        new_id=new_id,
        action_name="intent",
    )


def run_claim_check(
    *,
    claim: str,
    evidence: str,
    model: str,
    session: Optional[str],
    turn_key: str,
    classifier: ClassifierPort,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    now_ms: Callable[[], int],
    new_id: Callable[[], str],
) -> CheckOutcome:
    """Ask whether EVIDENCE actually supports CLAIM. Refuses (exit 2) only when the model says it does not."""
    validate_model(model)
    if not claim.strip():
        raise ValueError("claim-check: claim is empty")
    combined = f"CLAIM:\n{claim}\n\nEVIDENCE:\n{evidence if evidence.strip() else '(none provided)'}"
    return _evaluate_rule(
        spec=CLAIM_CHECK_RULE,
        text=combined,
        model=model,
        session=session,
        turn_key=turn_key,
        classifier=classifier,
        state=state,
        log=log,
        now_utc=now_utc,
        now_ms=now_ms,
        new_id=new_id,
        action_name="claim-check",
    )


def run_mode_set(
    *,
    target: str,
    mode: CheckMode,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    new_id: Callable[[], str],
    session: Optional[str],
) -> List[str]:
    names = list(ALL_RULES.keys()) if target == "all" else [target]
    for name in names:
        if name not in ALL_RULES:
            raise ValueError(f"unknown rule: {name!r}")
    utc = now_utc()
    for name in names:
        state.set_mode(name, mode)
        log.record_action(
            action_id=new_id(),
            utc=utc,
            action="mode",
            rule=name,
            playbook_id=ALL_RULES[name].playbook_id,
            model="",
            mode=mode.value,
            outcome="mode-updated",
            confidence=None,
            duration_ms=0,
            session=session,
        )
    return names


def run_mode_reset(
    *,
    target: str,
    state: StatePort,
    log: LogPort,
    now_utc: Callable[[], str],
    new_id: Callable[[], str],
    session: Optional[str],
) -> List[str]:
    """`mode RULE|all default`: drop the saved mode so each rule's built-in default applies. One `mode-reset` row per rule, with the default as its mode."""
    names = list(ALL_RULES.keys()) if target == "all" else [target]
    for name in names:
        if name not in ALL_RULES:
            raise ValueError(f"unknown rule: {name!r}")
    utc = now_utc()
    for name in names:
        state.clear_mode(name)
        log.record_action(
            action_id=new_id(),
            utc=utc,
            action="mode",
            rule=name,
            playbook_id=ALL_RULES[name].playbook_id,
            model="",
            mode=ALL_RULES[name].default_mode.value,
            outcome="mode-reset",
            confidence=None,
            duration_ms=0,
            session=session,
        )
    return names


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
) -> BenchResult:
    validate_model(model)
    if rule not in ALL_RULES:
        raise ValueError(f"unknown rule: {rule!r}")
    spec = ALL_RULES[rule]
    t0 = now_ms()
    pairs: List[Tuple[bool, bool]] = []
    total_in = 0
    total_out = 0
    total_cost = 0.0
    try:
        for text, expected in samples:
            verdict = classifier.classify(model, spec.question, text)
            pairs.append((expected, verdict.positive))
            total_in += verdict.input_tokens
            total_out += verdict.output_tokens
            total_cost += verdict.cost_usd
    except Exception as exc:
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
            input_tokens=total_in,
            output_tokens=total_out,
            cost_usd=round(total_cost, 8),
        )
        raise RuntimeError(err) from exc

    res = evaluate_bench(rule=rule, model=model, pairs=pairs)
    promoted = False
    if promote and res.eligible:
        state.set_mode(rule, CheckMode.ONCE)
        promoted = True
    log.record_action(
        action_id=new_id(),
        utc=now_utc(),
        action="bench",
        rule=rule,
        playbook_id=spec.playbook_id,
        model=model,
        mode=CheckMode.ONCE.value if promoted else state.get_mode(rule, spec.default_mode).value,
        outcome="promoted" if promoted else ("eligible" if res.eligible else "not-eligible"),
        confidence=res.precision,
        duration_ms=now_ms() - t0,
        session=session,
        input_tokens=total_in,
        output_tokens=total_out,
        cost_usd=round(total_cost, 8),
    )
    return res
